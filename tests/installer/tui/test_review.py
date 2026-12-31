"""The review modal: preview, approve, reject, not now, and a change that moved underneath."""

import dataclasses
import threading

from textual.app import App
from textual.widgets import Button, Log, Static
from textual.worker import WorkerCancelled

from installer.tui.bridge import PreparedApproval, Preview, make_card
from installer.tui.demo import DEMO_NOW, FakeBridge
from installer.tui.review import ReviewModal
from installer.tui.widgets import CardView
from tests.installer.tui.conftest import focus_and_press, on_top, press_within, run_app, wait_until

PID = "updates-schedule-3f9a1c"


class Host(App):
    """Opens the modal and records what it dismissed with."""

    def __init__(self, bridge, pid=PID):
        super().__init__()
        self.bridge, self.pid = bridge, pid
        self.results = []

    def on_mount(self):
        self.push_screen(ReviewModal(self.bridge, self.pid), self.results.append)


def open_or_closed(app):
    """True once the modal is up and ready (its worker started), or it has closed."""
    if app.results:
        return True
    return on_top(app, ReviewModal) and not app.screen.closed


async def settle(pilot):
    """Wait for the modal's worker, then for what it drew (or for its close) to land."""
    app = pilot.app
    await wait_until(pilot, lambda: open_or_closed(app))
    try:
        await app.workers.wait_for_complete()
    except WorkerCancelled:
        pass  # the modal closed while its worker was returning: the work is done
    await wait_until(pilot, lambda: open_or_closed(app))
    await pilot.pause()


async def approve_with_keys(pilot, app):
    """Move focus to Approve on purpose (it never starts there), then press Enter."""
    await focus_and_press(pilot, app.screen.query_one("#approve"), "enter")


def texts(app):
    return "\n".join(str(s.render()) for s in app.screen.query(Static))


def calls(bridge, name):
    return [c for c in bridge.calls if c[0] == name]


def test_review_modal_shows_the_preview():
    bridge = FakeBridge()
    app = Host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        shown = texts(app)
        assert "Turn on nightly updates at 06:00" in shown
        assert "Before" in shown and "After" in shown
        assert "• embeddington has no nightly update on this Mac." in shown
        assert "• macOS updates embeddington every night at 06:00, or when the Mac wakes." in shown
        assert "• Load it, so that it runs from tonight." in shown
        assert "No backup needed." in shown
        assert "Undo: embeddington settings set updates.enabled off" in shown
        for ident in ("approve", "reject", "not-now"):
            assert app.screen.query_one(f"#{ident}", Button).display
        assert not app.screen.query_one("#approve", Button).disabled

    run_app(app, scenario)


def test_review_modal_shows_a_backup_and_untrusted_text_literally():
    bridge = FakeBridge()
    preview = Preview(
        title="Change [bold]x[/] \x1b[31m",
        before=["[link=http://x]a[/link]"],
        after=["b"],
        steps=["s"],
        backup="copy of ~/.bashrc [x]",
        undo="u",
    )
    bridge.queue("prepare", preview)
    app = Host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        shown = texts(app)
        assert "Change [bold]x[/]" in shown and "\x1b" not in shown
        assert "[link=http://x]a[/link]" in shown
        assert "Backup: copy of ~/.bashrc [x]" in shown

    run_app(app, scenario)


def test_review_modal_approve_applies_and_dismisses():
    bridge = FakeBridge()
    app = Host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        await approve_with_keys(pilot, app)
        await settle(pilot)
        assert calls(bridge, "approve") == [("approve", (PID,))]
        assert app.results == ["applied"]
        assert [p.status for p in bridge.proposals] == ["applied"]

    run_app(app, scenario)


def test_review_modal_streams_lines_into_the_log_literally(monkeypatch):
    bridge = FakeBridge()
    bridge.proposals[0].preview["steps"] = ["step [bold] one", "[/] two"]
    app = Host(bridge)
    seen = []
    real_finish = ReviewModal._finish

    def finish(self, result):
        seen.extend(self.query_one(Log).lines)  # read the log just before the modal closes
        real_finish(self, result)

    monkeypatch.setattr(ReviewModal, "_finish", finish)

    async def scenario(pilot):
        await settle(pilot)
        await approve_with_keys(pilot, app)
        await settle(pilot)

    run_app(app, scenario)
    assert seen == ["step [bold] one", "[/] two"]
    assert app.results == ["applied"]


def test_review_modal_reject():
    bridge = FakeBridge()
    app = Host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        await pilot.click("#reject")
        await settle(pilot)
        assert calls(bridge, "reject") == [("reject", (PID,))]
        assert not calls(bridge, "approve")
        assert app.results == ["rejected"]

    run_app(app, scenario)


def test_review_modal_handles_resolved_and_changed():
    # EMB-82: it was applied somewhere else. The card shows; nothing is applied again.
    resolved = make_card("EMB-82", "That change was already done.", "Nothing to do.")
    bridge = FakeBridge().queue("approve", resolved)
    app = Host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        await approve_with_keys(pilot, app)
        await settle(pilot)
        card = app.screen.query_one(CardView)
        assert card.card["code"] == "EMB-82"
        assert "That change was already done." in texts(app)
        assert app.screen.query_one("#approve", Button).disabled
        assert app.screen.query_one("#reject", Button).disabled
        assert not app.screen.query_one("#new-preview", Button).display
        assert len(calls(bridge, "approve")) == 1
        await press_within(pilot, "enter")  # focus sits on Not now: closes, nothing more
        await settle(pilot)
        assert app.results == [None] and len(calls(bridge, "approve")) == 1

    run_app(app, scenario)

    # EMB-81 reads the same: no way to approve again.
    gone = make_card("EMB-81", "No longer waiting.", "See: embeddington pending")
    bridge = FakeBridge().queue("approve", gone)
    app = Host(bridge)

    async def scenario81(pilot):
        await settle(pilot)
        await approve_with_keys(pilot, app)
        await settle(pilot)
        assert app.screen.query_one(CardView).card["code"] == "EMB-81"
        assert not app.screen.query_one("#new-preview", Button).display
        await press_within(pilot, "escape")
        await settle(pilot)
        assert app.results == [None] and len(calls(bridge, "approve")) == 1

    run_app(app, scenario81)

    # EMB-72: the preview changed; "Show the new preview" prepares again.
    changed = make_card("EMB-72", "The preview changed.", "Look again.")
    new = Preview("A newer title", ["now"], ["then"], ["do it"], "a copy", "undo it")
    prepared = PreparedApproval(dataclasses.replace(FakeBridge().proposals[0]), new, "f2", DEMO_NOW)
    bridge = FakeBridge().queue("approve", changed).queue("prepare", None, prepared)
    app = Host(bridge)

    async def scenario72(pilot):
        await settle(pilot)
        await approve_with_keys(pilot, app)
        await settle(pilot)
        button = app.screen.query_one("#new-preview", Button)
        assert button.display and not button.disabled
        assert app.screen.query_one("#approve", Button).disabled
        await pilot.click("#new-preview")
        await settle(pilot)
        assert len(calls(bridge, "prepare")) == 2
        shown = texts(app)
        assert "A newer title" in shown and "Backup: a copy" in shown
        assert not app.screen.query(CardView)
        assert not app.screen.query_one("#new-preview", Button).display
        assert not app.screen.query_one("#approve", Button).disabled
        await approve_with_keys(pilot, app)
        await settle(pilot)
        assert app.results == ["applied"] and len(calls(bridge, "approve")) == 2

    run_app(app, scenario72)


def test_review_modal_repeated_changed_cards_do_not_collide():
    changed = make_card("EMB-72", "The preview changed.", "Look again.")
    bridge = FakeBridge().queue("approve", changed, changed)
    app = Host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        for _ in range(2):
            await approve_with_keys(pilot, app)
            await settle(pilot)
            assert app.screen.query_one("#new-preview", Button).display
            await pilot.click("#new-preview")
            await settle(pilot)
        assert len(app.screen.query(CardView)) == 0 and not app.results

    run_app(app, scenario)


def test_review_modal_prepare_failure_shows_the_card():
    gone = make_card("EMB-81", "Nothing called x is waiting.", "See: embeddington pending")
    app = Host(FakeBridge(fail={"prepare": gone}))

    async def scenario(pilot):
        await settle(pilot)
        assert app.screen.query_one(CardView).card == gone
        assert gone["summary"] in texts(app) and gone["fix"] in texts(app)
        assert app.screen.query_one("#approve", Button).disabled
        await press_within(pilot, "escape")
        await settle(pilot)
        assert app.results == [None]

    run_app(app, scenario)


def test_review_modal_reject_failure_keeps_it_open():
    app = Host(FakeBridge(fail={"reject": "EMB-81"}))

    async def scenario(pilot):
        await settle(pilot)
        await pilot.click("#reject")
        await settle(pilot)
        assert app.screen.query_one(CardView).card["code"] == "EMB-81"
        assert not app.results

    run_app(app, scenario)


def test_not_now_leaves_pending():
    bridge = FakeBridge()
    app = Host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        await press_within(pilot, "escape")
        await settle(pilot)
        assert app.results == [None]
        assert not calls(bridge, "approve") and not calls(bridge, "reject")
        assert [p.status for p in bridge.proposals] == ["pending"]

    run_app(app, scenario)

    bridge = FakeBridge()
    app = Host(bridge)

    async def click_it(pilot):
        await settle(pilot)
        await pilot.click("#not-now")
        await settle(pilot)
        assert app.results == [None] and not calls(bridge, "approve")

    run_app(app, click_it)


def test_escape_is_ignored_while_applying():
    app = Host(FakeBridge())

    async def scenario(pilot):
        await settle(pilot)
        app.screen.working = True
        await press_within(pilot, "escape")
        assert app.results == []

    run_app(app, scenario)


def test_review_modal_fits_80_by_24():
    app = Host(FakeBridge())

    async def scenario(pilot):
        await settle(pilot)
        for ident in ("approve", "reject", "not-now"):
            region = app.screen.query_one(f"#{ident}").region
            assert region.bottom <= 24 and region.right <= 80, ident

    run_app(app, scenario, size=(80, 24))


def test_enter_right_after_the_preview_does_not_approve():
    bridge = FakeBridge()
    app = Host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        assert app.screen.focused is app.screen.query_one("#not-now")
        await press_within(pilot, "enter")
        await settle(pilot)
        assert app.results == [None]
        assert not calls(bridge, "approve") and not calls(bridge, "reject")

    run_app(app, scenario)


def test_double_approve_calls_approve_once():
    release = threading.Event()
    bridge = FakeBridge()
    original = bridge.approve
    started = []

    def slow(prepared, *, on_line=None):
        started.append(prepared.proposal.id)
        assert release.wait(5)
        return original(prepared, on_line=on_line)

    bridge.approve = slow
    app = Host(bridge)

    async def scenario(pilot):
        await settle(pilot)
        await approve_with_keys(pilot, app)
        modal = app.screen
        modal._approve_pressed()  # a second press while the worker runs
        await press_within(pilot, "enter")
        await wait_until(pilot, lambda: started)
        assert started == [PID]
        release.set()
        await settle(pilot)
        assert app.results == ["applied"] and len(calls(bridge, "approve")) == 1

    try:
        run_app(app, scenario)
    finally:
        release.set()


def test_escape_closes_while_prepare_hangs_and_a_late_result_is_dropped():
    release = threading.Event()
    bridge = FakeBridge()
    original = bridge.prepare

    def hang(id):
        assert release.wait(5)
        return original(id)

    bridge.prepare = hang
    app = Host(bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: app.results)
        assert app.results == [None]
        release.set()
        await settle(pilot)  # the late prepare result lands on a closed modal: no crash
        assert app.results == [None]

    try:
        run_app(app, scenario)
    finally:
        release.set()
