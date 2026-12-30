"""The control center's Errors and Pending tabs."""

import dataclasses

import pytest
from textual.widgets import Button, DataTable, Static, Switch

from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import make_card
from installer.tui.control import NAV, TAB_BUILDERS, ControlCenter
from installer.tui.control import common as common_module
from installer.tui.control.errors import EMPTY_TEXT as ERRORS_EMPTY
from installer.tui.control.errors import ErrorsTab
from installer.tui.control.pending import EMPTY_TEXT as PENDING_EMPTY
from installer.tui.control.pending import PendingTab
from installer.tui.demo import DEMO_NOW, FakeBridge, FakeFlowRunner, block, result
from installer.tui.review import ReviewModal
from tests.installer.tui.conftest import (
    focus_and_press,
    mounted,
    on_top,
    press_within,
    reads_in_flight,
    ready,
    run_app,
    wait_until,
)


@pytest.fixture(autouse=True)
def demo_clock(monkeypatch):
    """Relative times read the demo's fixed clock."""
    monkeypatch.setattr(common_module, "now", lambda: DEMO_NOW)


def make_app(bridge=None):
    bridge = bridge if bridge is not None else FakeBridge()
    return EmbeddingtonApp(bridge, FakeFlowRunner(), start="control"), bridge


def texts(node):
    parts = []
    for w in node.query("*"):
        if isinstance(w, Static):
            parts.append(str(w.render()))
        if isinstance(w, Button):
            parts.append(str(w.label))
        if isinstance(w, DataTable):
            for i in range(w.row_count):
                parts.extend(str(c) for c in w.get_row_at(i))
    return "\n".join(parts)


def labels(screen):
    tabs = screen.query_one("#tabs")
    return {nav.id: tabs.get_tab(f"tab-{nav.id}").label_text for nav in NAV}


def calls(bridge, name):
    return [c for c in bridge.calls if c[0] == name]


async def open_errors(pilot, app):
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    await press_within(pilot, "8")
    tab = app.screen.query_one(ErrorsTab)
    await wait_until(pilot, lambda: "cards" in tab.data and not tab._inflight)
    await wait_until(pilot, lambda: ready(tab))
    return tab


async def open_pending(pilot, app):
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    await press_within(pilot, "9")
    tab = app.screen.query_one(PendingTab)
    await wait_until(pilot, lambda: "pending" in tab.data and not tab._inflight)
    await wait_until(pilot, lambda: ready(tab))
    return tab


def two_cards():
    older = make_card("EMB-41", "The download stopped (ConnectionError).", "Check the network.")
    newer = make_card(
        "EMB-21",
        "The graph store did not answer.",
        "Start the container runtime.",
        fix_command="embeddington check",
    )
    return [
        {**newer, "at": "2026-12-12T08:00:00+00:00", "flow": "update"},
        {**older, "at": "2026-12-09T06:01:12+00:00", "flow": "update"},
    ]


def test_tabs_are_plugged_in():
    assert "errors" in TAB_BUILDERS and "pending" in TAB_BUILDERS


# ---- Errors -----------------------------------------------------------------------------


def test_errors_list_and_detail():
    bridge = FakeBridge()
    bridge.cards_data = two_cards()
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        table = tab.query_one("#errors-table", DataTable)
        assert table.row_count == 2
        first = [str(c) for c in table.get_row_at(0)]
        assert any("EMB-21" in c for c in first) and any("did not answer" in c for c in first)
        assert any("ago" in c for c in first)  # when, in words
        # the newest is open; its card is shown in full
        await wait_until(pilot, lambda: mounted(tab, "CardView"))
        assert "embeddington check" in texts(tab.query_one("#errors-detail"))
        # moving to the older one shows its card
        await focus_and_press(pilot, table, "down")
        await wait_until(
            pilot, lambda: "Check the network." in texts(tab.query_one("#errors-detail"))
        )
        assert "Start the container runtime." not in texts(tab.query_one("#errors-detail"))
        await wait_until(pilot, lambda: not reads_in_flight(app))
        assert labels(app.screen)["errors"] == "Errors (2)"

    run_app(app, scenario)


def card_at(minute, code="EMB-41"):
    said = make_card(code, f"What went wrong at {minute}.", f"The fix of {minute}.")
    return {**said, "at": f"2026-12-12T07:{minute:02}:00+00:00", "flow": "update"}


NEW, A, B, C = card_at(40, "EMB-31"), card_at(30), card_at(20), card_at(10)


@pytest.mark.parametrize(
    "before, row, after, then",
    [
        ([A, B, C], 1, [NEW, A, B, C], 2),
        ([A, B, C], 0, [NEW, A, B, C], 1),
        ([A, B, C], 1, [NEW, A, C], 0),
        ([A, B, C], 2, [NEW, A, B], 0),
        ([A, B, dict(B), C], 2, [A, B, dict(B), C], 2),
        ([A, B, dict(B), C], 1, [NEW, A, B, dict(B), C], 2),
        ([B, dict(B), C], 1, [dict(B), B, dict(B), C], 2),
        ([A, B, dict(B)], 1, [NEW, A, B], 2),
    ],
    ids=[
        "a-new-one-on-top",
        "the-first-one-too",
        "gone",
        "gone-at-the-end",
        "the-second-of-two-equal",
        "the-first-of-two-equal",
        "a-third-equal-one",
        "one-of-two-equal-gone",
    ],
)
def test_errors_reading_again_keeps_the_card_being_read(before, row, after, then):
    """New cards come in on top: the row number of the card changes, not the card."""
    bridge = FakeBridge()
    bridge.cards_data = before
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        table = tab.query_one("#errors-table", DataTable)
        table.move_cursor(row=row)
        reading = before[row]["fix"]
        await wait_until(pilot, lambda: reading in texts(tab.query_one("#errors-card")))
        await wait_until(pilot, lambda: not reads_in_flight(app))
        bridge.cards_data = after
        read = len(calls(bridge, "cards"))
        await press_within(pilot, "r")
        await wait_until(pilot, lambda: len(calls(bridge, "cards")) > read)
        await wait_until(pilot, lambda: not reads_in_flight(app) and table.row_count == len(after))
        await pilot.pause()
        assert table.cursor_row == then
        await wait_until(pilot, lambda: mounted(tab, "#errors-card CardView"))
        assert after[then]["fix"] in texts(tab.query_one("#errors-card"))

    run_app(app, scenario)


def test_errors_empty_state_text():
    bridge = FakeBridge()
    bridge.cards_data = []
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        assert ERRORS_EMPTY == "Nothing's broken, man. The Dude abides."
        assert ERRORS_EMPTY in texts(tab)
        assert not tab.query_one("#errors-table", DataTable).display
        await wait_until(pilot, lambda: not reads_in_flight(app))
        assert labels(app.screen)["errors"] == "Errors"

    run_app(app, scenario)


def test_errors_read_failure_shows_card_and_pending_still_works():
    bridge = FakeBridge(fail={"cards": "EMB-21"})
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        await wait_until(pilot, lambda: mounted(tab, "CardView") and "EMB-21" in texts(tab))
        assert "Traceback" not in texts(tab)
        await press_within(pilot, "9")
        pending = app.screen.query_one(PendingTab)
        await wait_until(pilot, lambda: "pending" in pending.data and ready(pending))
        assert "Turn on nightly updates" in texts(pending)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_errors_plain_exception_is_emb99_card():
    class Boom(FakeBridge):
        def cards(self, limit=20):
            raise RuntimeError("CANARYSECRET")

    app, bridge = make_app(Boom())

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        await wait_until(pilot, lambda: mounted(tab, "CardView") and "EMB-99" in texts(tab))
        assert "CANARYSECRET" not in texts(tab)

    run_app(app, scenario)


def test_errors_text_is_not_markup_and_odd_rows_do_not_crash():
    bridge = FakeBridge()
    card = make_card("EMB-41", "[red]boom[/] [link=x]y", "Fix [b]it[/b]")
    bridge.cards_data = [
        {**card, "at": "not a time", "flow": "[x]"},
        {"summary": None, "at": None},
        "not a dict",
    ]
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        await wait_until(pilot, lambda: mounted(tab, "CardView"))
        shown = texts(tab)
        assert "[red]boom[/] [link=x]y" in shown
        assert "Fix [b]it[/b]" in shown
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_errors_copy_for_claude_button_and_key():
    app, bridge = make_app()

    async def scenario(pilot):
        tab = await open_errors(pilot, app)
        copied = []
        app.copy_to_clipboard = copied.append
        await focus_and_press(pilot, tab.query_one("#errors-copy", Button), "enter")
        await wait_until(pilot, lambda: len(calls(bridge, "bundle")) == 1 and copied)
        await press_within(pilot, "b")
        await wait_until(pilot, lambda: len(calls(bridge, "bundle")) == 2)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


# ---- Pending ----------------------------------------------------------------------------


def test_pending_lists_title_by_when_and_why():
    app, bridge = make_app()

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        table = tab.query_one("#pending-table", DataTable)
        assert table.row_count == 1
        row = " | ".join(str(c) for c in table.get_row_at(0))
        assert "Turn on nightly" in row and "an unattended" in row and "minutes ago" in row
        # the full text is in the detail under the table
        await wait_until(pilot, lambda: "Why: an unattended run set updates.enabled" in texts(tab))
        assert "Turn on nightly updates at 06:00" in texts(tab.query_one("#pending-detail"))
        assert "Proposed by an unattended run" in texts(tab.query_one("#pending-detail"))
        assert not tab.query_one("#review", Button).disabled
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_pending_review_approve_refreshes_counts():
    app, bridge = make_app()

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: labels(app.screen)["pending"] == "Pending (1)")
        tab = await open_pending(pilot, app)
        await focus_and_press(pilot, tab.query_one("#review", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        modal = app.screen
        await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
        assert modal.query_one("#not-now", Button).has_focus  # R10
        await focus_and_press(pilot, modal.query_one("#approve", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: labels(app.screen)["pending"] == "Pending")
        await wait_until(pilot, lambda: PENDING_EMPTY in texts(tab))
        assert len(calls(bridge, "approve")) == 1
        assert bridge.proposals[0].status == "applied"
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_pending_shows_what_an_approved_change_said():
    """What comes next is in it (open OrbStack, sign in again), and the review closes by itself."""
    app, bridge = make_app()
    bridge.approval_result = "Installed Docker Engine. " + "Sign in again [b]first[/b]. " * 12

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        await focus_and_press(pilot, tab.query_one("#review", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        modal = app.screen
        await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
        await focus_and_press(pilot, modal.query_one("#approve", Button), "enter")
        await wait_until(pilot, lambda: app._notifications)
        (note,) = app._notifications
        assert note.message == bridge.approval_result.strip()
        assert note.markup is False and note.timeout > 15  # long enough to read it
        # It stays in the list of decided changes, all of it.
        await wait_until(pilot, lambda: not reads_in_flight(app))
        tab.query_one("#show-resolved", Switch).value = True
        await wait_until(pilot, lambda: bridge.approval_result.strip() in texts(tab))
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_quit_is_refused_while_a_change_is_being_applied():
    """Ctrl+Q during the review's apply says so and leaves the app running; nothing runs twice."""
    import threading

    gate = threading.Event()

    class Gated(FakeBridge):
        def approve(self, prepared, *, on_line=None):
            gate.wait(5)
            return super().approve(prepared, on_line=on_line)

    app, bridge = make_app(Gated())
    notes = []

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        tab = await open_pending(pilot, app)
        await focus_and_press(pilot, tab.query_one("#review", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        modal = app.screen
        await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
        await focus_and_press(pilot, modal.query_one("#approve", Button), "enter")
        await wait_until(pilot, lambda: modal.working)
        app.notify = lambda text, **kw: notes.append(text)
        await press_within(pilot, "ctrl+q")  # a modal swallows plain q; Ctrl+Q is the way out
        await wait_until(pilot, lambda: notes)
        assert app.is_running
        assert notes == ["A change is being applied. Quit once it finishes."]
        gate.set()
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert len(calls(bridge, "approve")) == 1
        assert app.is_running

    try:
        run_app(app, scenario)
    finally:
        gate.set()


def test_pending_enter_on_the_row_opens_the_review():
    app, bridge = make_app()

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        await focus_and_press(pilot, tab.query_one("#pending-table", DataTable), "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        assert app.screen.proposal_id == bridge.proposals[0].id
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: not reads_in_flight(app))
        assert calls(bridge, "approve") == []
        assert labels(app.screen)["pending"] == "Pending (1)"

    run_app(app, scenario)


@pytest.mark.parametrize("key", ["p", "9"])
def test_the_key_of_the_open_tab_leaves_the_selection_where_it_is(key):
    app, _bridge = make_app()

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        table = tab.query_one("#pending-table", DataTable)
        table.focus()
        await wait_until(pilot, lambda: app.focused is table)
        await press_within(pilot, key)
        await pilot.pause()
        assert app.focused is table
        await press_within(pilot, "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))

    run_app(app, scenario)


def test_pending_reject_opens_the_review_and_rejects_only_from_the_modal():
    app, bridge = make_app()

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: labels(app.screen)["pending"] == "Pending (1)")
        tab = await open_pending(pilot, app)
        pid = bridge.proposals[0].id
        await focus_and_press(pilot, tab.query_one("#reject", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        modal = app.screen
        assert modal.proposal_id == pid
        await wait_until(pilot, lambda: not modal.query_one("#reject", Button).disabled)
        assert modal.query_one("#not-now", Button).has_focus  # R10
        assert calls(bridge, "reject") == []  # the list never rejects
        await focus_and_press(pilot, modal.query_one("#reject", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert calls(bridge, "reject") == [("reject", (pid,))]
        await wait_until(pilot, lambda: PENDING_EMPTY in texts(tab))
        await wait_until(pilot, lambda: labels(app.screen)["pending"] == "Pending")
        assert bridge.proposals[0].status == "rejected"
        assert calls(bridge, "approve") == []
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_a_stray_enter_on_the_lists_reject_never_rejects():
    app, bridge = make_app()

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        await focus_and_press(pilot, tab.query_one("#reject", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        await wait_until(pilot, lambda: not app.screen.query_one("#approve", Button).disabled)
        await press_within(pilot, "enter")  # a second stray Enter lands on Not now
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: not reads_in_flight(app))
        assert calls(bridge, "reject") == [] and calls(bridge, "approve") == []
        assert bridge.proposals[0].status == "pending"
        assert labels(app.screen)["pending"] == "Pending (1)"

    run_app(app, scenario)


def test_pending_show_resolved():
    bridge = FakeBridge()
    bridge.add_proposal("runtime-install-aaaaaa", "runtime-install", "Install a container runtime")
    bridge.proposals[1] = dataclasses.replace(bridge.proposals[1], status="applied")
    bridge.add_proposal("setting-bbbbbb", "setting", "Set ui.theme to phosphor")
    bridge.proposals[2] = dataclasses.replace(bridge.proposals[2], status="rejected")
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        table = tab.query_one("#pending-table", DataTable)
        assert table.row_count == 1
        assert "Install a container runtime" not in texts(tab)
        await focus_and_press(pilot, tab.query_one("#show-resolved", Switch), "enter")
        await wait_until(pilot, lambda: table.row_count == 3 and not tab._inflight)
        assert ("pending", (True,)) in calls(bridge, "pending")
        shown = texts(tab)
        assert "applied" in shown and "rejected" in shown and "pending" in shown
        # the nav count still counts only what waits
        await wait_until(pilot, lambda: not reads_in_flight(app))
        assert labels(app.screen)["pending"] == "Pending (1)"
        # a resolved row cannot be reviewed or rejected
        await focus_and_press(pilot, table, "down")
        await wait_until(pilot, lambda: tab.query_one("#review", Button).disabled)
        assert tab.query_one("#reject", Button).disabled
        # and switching it off brings the short list back
        await focus_and_press(pilot, tab.query_one("#show-resolved", Switch), "enter")
        await wait_until(pilot, lambda: table.row_count == 1 and not tab._inflight)

    run_app(app, scenario)


def test_proposal_text_is_not_markup():
    bridge = FakeBridge()
    bridge.proposals[0] = dataclasses.replace(
        bridge.proposals[0],
        why="[red]x",
        proposed_by="[bold]someone[/]",
        preview={**bridge.proposals[0].preview, "title": "[link=x]Turn it on[/link]"},
    )
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        await wait_until(pilot, lambda: "[red]x" in texts(tab))
        shown = texts(tab)
        assert "[bold]someone[/]" in shown
        assert "[link=x]Turn it on[/link]" in shown
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_pending_read_failure_shows_card_and_errors_still_work():
    bridge = FakeBridge(fail={"pending": "EMB-71"})
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        await wait_until(pilot, lambda: mounted(tab, "CardView") and "EMB-71" in texts(tab))
        assert not tab.query_one("#pending-table", DataTable).display
        assert tab.query_one("#review", Button).disabled
        await press_within(pilot, "8")
        errors = app.screen.query_one(ErrorsTab)
        await wait_until(pilot, lambda: "cards" in errors.data and ready(errors))
        assert "EMB-41" in texts(errors)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_pending_refresh_never_piles_up_reads():
    app, bridge = make_app()

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        before = len(calls(bridge, "pending"))
        for _ in range(5):
            tab.refresh_data()
        await wait_until(pilot, lambda: not tab._inflight)
        assert len(calls(bridge, "pending")) - before <= 2
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_long_lists_keep_the_actions_on_an_80x24_screen():
    bridge = FakeBridge()
    for n in range(30):
        bridge.add_proposal(f"setting-{n:06x}", "setting", f"Set thing number {n} to a value")
    bridge.cards_data = [
        {**c, "summary": "long " * 60, "at": "2026-12-12T08:00:00+00:00"} for c in two_cards()
    ] * 10
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        for button in ("#review", "#reject"):
            region = tab.query_one(button, Button).region
            assert region.height > 0 and region.bottom <= 24
        for box in ("#pending-table", "#pending-detail"):
            region = tab.query_one(box).region
            assert region.height > 0 and region.bottom <= 24, box
        errors = await open_errors(pilot, app)
        for box in ("#errors-copy", "#errors-table", "#errors-detail"):
            region = errors.query_one(box).region
            assert region.height > 0 and region.bottom <= 24, box
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario, size=(80, 24))


def test_review_of_an_item_resolved_elsewhere_shows_the_card_and_refreshes():
    bridge = FakeBridge()
    bridge.queue("prepare", make_card("EMB-81", "Nothing called x is waiting.", "Look again."))
    app, bridge = make_app(bridge)

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        await focus_and_press(pilot, tab.query_one("#review", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        await wait_until(pilot, lambda: mounted(app.screen, "CardView"))
        bridge.proposals[0].status = "applied"  # applied in another terminal meanwhile
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: PENDING_EMPTY in texts(tab))
        await wait_until(pilot, lambda: not reads_in_flight(app))
        assert calls(bridge, "approve") == []

    run_app(app, scenario)


def test_a_late_read_after_the_tab_is_gone_is_harmless():
    app, bridge = make_app()

    async def scenario(pilot):
        tab = await open_pending(pilot, app)
        await tab.remove()
        tab._arrived([], False)  # a late answer must not raise
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_b_on_errors_works_during_another_flow_and_a_second_press_says_so():
    import threading

    gate = threading.Event()

    class Slow(FakeBridge):
        def bundle(self):
            gate.wait(5)
            return super().bundle()

    flows = FakeFlowRunner([[block(), result(0, {})]])
    app = EmbeddingtonApp(Slow(), flows, start="control")

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        home = app.screen.home
        await wait_until(pilot, lambda: ready(home))
        home.start_flow("check")  # another tab's flow now runs
        await wait_until(pilot, lambda: flows.blocked)
        assert app.screen.flow_running
        await press_within(pilot, "8")
        tab = app.screen.query_one(ErrorsTab)
        await wait_until(pilot, lambda: "cards" in tab.data and ready(tab))
        notes = []
        app.notify = lambda text, **kw: notes.append(text)
        copied = []
        app.copy_to_clipboard = copied.append
        await press_within(pilot, "b")
        await wait_until(pilot, lambda: tab._bundle_busy)
        await press_within(pilot, "b")  # while copying: says so, starts nothing
        assert notes == ["Already copying the bundle."]
        gate.set()
        await wait_until(pilot, lambda: len(copied) == 1 and not tab._bundle_busy)
        assert len([n for n in notes if "copied for Claude" in n]) == 1
        flows.release()
        await wait_until(pilot, lambda: not app.screen.flow_running)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)
