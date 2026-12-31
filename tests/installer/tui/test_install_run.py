"""Install screens 3 and 4: the scoreboard run, pauses for your turn, and the receipt."""

import asyncio
import json
import os
import signal
import stat
import sys
import time
from pathlib import Path

import pytest
from textual.app import App
from textual.widgets import Button, Log, Static

from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import INSTALL_STEPS, UPDATE_STEPS, BridgeError, make_card
from installer.tui.control import ControlCenter
from installer.tui.demo import FakeBridge, FakeFlowRunner, block, line, result, sleep, step
from installer.tui.flows import FlowRunner
from installer.tui.install import Answers
from installer.tui.install.choices import ChoicesScreen
from installer.tui.install.done import DONE_HEADER, OPEN_AGAIN, DoneScreen, WaitingItems
from installer.tui.install.run import (
    STARTING,
    STEP_SENTENCES,
    STOP_QUESTION,
    Frame,
    Lane,
    RunScreen,
    StopConfirm,
    download_size,
    elapsed_text,
)
from installer.tui.review import ReviewModal
from installer.tui.widgets import CardView
from tests.installer.tui.conftest import (
    focus_and_press,
    mounted,
    on_top,
    press_within,
    run_app,
    wait_until,
)

FAKE = Path(__file__).with_name("fake_flow.py")
RUNTIME_ID = "runtime-install-ab12cd"
FAILED_CARD = make_card(
    "EMB-21",
    "The container runtime didn't answer.",
    "Start your container app, then try again.",
    fix_command="embeddington check",
)


class Host(App):
    """Opens a RunScreen (or any screen) and records what it dismissed with."""

    def __init__(self, make, bridge=None):
        super().__init__()
        self.make, self.results = make, []
        self.bridge = bridge or FakeBridge()

    def on_mount(self):
        self.push_screen(self.make(self), self.results.append)


def run_host(runner, answers=None, size_bytes=None, bridge=None):
    bridge = bridge or FakeBridge()
    answers = answers if answers is not None else Answers({"runtime": "use"})
    return Host(lambda _app: RunScreen(runner, answers, size_bytes, bridge=bridge), bridge)


def texts(screen):
    return "\n".join(str(s.render()) for s in screen.query(Static))


def frame(screen, n) -> Frame:
    return screen.query_one(f"#frame-{n}", Frame)


def done_doc(**extra):
    doc = {
        "schema": 1,
        "kind": "install-result",
        "ok": True,
        "exit_code": 0,
        "receipt": ["Installed embeddington and started it.", "Claude Code: connected."],
        "pending": [],
        "errors": [],
    }
    doc.update(extra)
    return doc


async def press_button(pilot, screen, selector):
    """Press Enter on a button once its screen is ready and the button has the focus."""
    await focus_and_press(pilot, screen.query_one(selector, Button), "enter")


async def walk_to_run(pilot, app):
    """Welcome → Next → Install on the full app; returns once the run screen is up."""
    await wait_until(
        pilot,
        lambda: mounted(app.screen, "#next") and not app.screen.query_one("#next").disabled,
    )
    await press_button(pilot, app.screen, "#next")
    await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
    await press_button(pilot, app.screen, "#install")
    await wait_until(pilot, lambda: any(isinstance(s, RunScreen) for s in app.screen_stack))


# ---- pure helpers ---------------------------------------------------------------------


def test_elapsed_text_reads_like_a_clock():
    assert elapsed_text(0) == "0s"
    assert elapsed_text(59.9) == "59s"
    assert elapsed_text(190) == "3m 10s"
    assert elapsed_text(3600 + 120) == "1h 02m"


def test_download_size_sums_the_answered_releases():
    bridge = FakeBridge()
    offered = bridge.offered_data
    every = sum(o.baseline_size_bytes for o in offered)
    assert download_size(offered, "all") == every
    first, second = offered[0], offered[1]
    pair = f"{first.name},{second.name}"
    assert download_size(offered, pair) == first.baseline_size_bytes + second.baseline_size_bytes
    assert download_size(offered, "nowhere") is None
    assert download_size([], "all") is None
    assert download_size(offered, None) is None


# ---- the scoreboard -------------------------------------------------------------------


def test_frames_follow_progress_events(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(
        step("check", "start"), step("check", "done"), step("docker", "start"), block()
    )
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        screen = app.screen
        frames = list(screen.query(Frame))
        assert [f.number for f in frames] == list(range(1, 11))
        assert [f.name for f in frames] == list(INSTALL_STEPS)
        assert (frame(screen, 1).mark, frame(screen, 1).word) == ("╳", "strike")
        assert (frame(screen, 2).mark, frame(screen, 2).word) == ("●", "rolling")
        assert (frame(screen, 3).mark, frame(screen, 3).word) == ("·", "")
        shown = str(frame(screen, 2).render())
        assert "docker" in shown and "rolling" in shown and "2" in shown
        assert "strike" in str(frame(screen, 1).render())
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_every_frame_state_has_its_mark_and_word(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(
        step("check", "done"),
        step("docker", "skipped"),
        step("stack", "failed", "EMB-21"),
        step("graph", "waiting"),
        step("prove", "start"),
        step("nonsense", "start"),  # an unknown step is ignored
        step("record", "exploded"),  # an unknown state is ignored
        block(),
    )
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        screen = app.screen
        got = [(frame(screen, n).mark, frame(screen, n).word) for n in range(1, 7)]
        assert got == [
            ("╳", "strike"),
            ("/", "spare"),
            ("✕", "gutter"),
            ("◆", "your turn"),
            ("●", "rolling"),
            ("·", ""),
        ]
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_the_running_step_is_said_in_a_plain_sentence(tmp_path):
    """ "stack" and "prove" are the engine's words; a person gets a sentence (issue 223)."""
    runner = FakeFlowRunner(state_dir=tmp_path).script(
        block(),
        step("check", "start"),
        step("check", "done"),
        step("stack", "start"),
        block(),
        step("stack", "done"),
        step("prove", "start"),
        block(),
        step("prove", "failed", "EMB-50"),
        result(1, {"errors": [FAILED_CARD]}),
    )
    app = run_host(runner)

    async def scenario(pilot):
        def says(sentence):
            return lambda: str(app.screen.query_one("#run-step").render()) == sentence

        await wait_until(pilot, lambda: on_top(app, RunScreen))
        await wait_until(pilot, says(STARTING))  # before the first step has started
        await wait_until(pilot, lambda: runner.blocked)
        runner.release()
        await wait_until(pilot, says(STEP_SENTENCES["stack"]))
        assert "search model" in STEP_SENTENCES["stack"]
        await wait_until(pilot, lambda: runner.blocked)
        runner.release()
        await wait_until(pilot, says(STEP_SENTENCES["prove"]))
        await wait_until(pilot, lambda: runner.blocked)
        runner.release()
        await wait_until(pilot, lambda: not runner.running)
        await wait_until(pilot, says(""))  # nothing runs any more: the card says the rest

    run_app(app, scenario)


@pytest.mark.parametrize("name", sorted({*INSTALL_STEPS, *UPDATE_STEPS}))
def test_every_step_has_its_sentence(name):
    sentence = STEP_SENTENCES[name]
    assert sentence[0].isupper() and sentence.endswith(".") and len(sentence) <= 78


def test_lane_rolls_while_the_graph_frame_rolls(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(
        step("check", "done"), step("graph", "start"), block(), step("graph", "done"), block()
    )
    app = run_host(runner, size_bytes=1_234_000_000)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        lane = app.screen.query_one(Lane)
        assert lane.display
        first = str(lane.render())
        assert "▲" in first and "●" in first
        assert "Downloading and restoring the graph · about 1.2 GB · " in first
        await wait_until(pilot, lambda: str(lane.render()) != first, seconds=2)
        runner.release()
        await wait_until(pilot, lambda: frame(app.screen, 4).word == "strike")
        await wait_until(pilot, lambda: not lane.display)
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_lane_label_leaves_out_an_unknown_size(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(step("graph", "start"), block())
    app = run_host(runner, size_bytes=None)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        label = str(app.screen.query_one(Lane).render()).splitlines()[-1]
        assert label.startswith("Downloading and restoring the graph · ")
        assert "about" not in label
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_log_shows_bracket_text_literally(tmp_path):
    tricky = "[bold]x[/] [link=y]z"
    runner = FakeFlowRunner(state_dir=tmp_path).script(
        line(tricky), line("[/]"), line("\x1b[31mred\x1b[0m"), block()
    )
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        log = app.screen.query_one("#run-log", Log)
        assert tricky in log.lines
        assert "[/]" in log.lines
        assert any("red" in shown and "\x1b" not in shown for shown in log.lines)
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


# ---- the answers file -----------------------------------------------------------------


def test_answers_file_is_private_and_removed_after(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(step("check", "start"), block())
    answers = Answers({"runtime": "use", "updates": "on", "updates_time": "07:30"}, {"updates"})
    app = run_host(runner, answers=answers)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        files = list(tmp_path.glob("answers-*.json"))
        assert len(files) == 1
        path = files[0]
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert runner.runs == [["install", "--answers", str(path), "--json"]]
        # Only what the person changed is written: the engine counts a file's answers as
        # given, and fills every other one with the plan's own default.
        assert json.loads(path.read_text()) == {"updates": "on"}
        runner.release()
        await wait_until(pilot, lambda: not runner.running)
        await wait_until(pilot, lambda: list(tmp_path.glob("answers-*.json")) == [])

    run_app(app, scenario)


def test_plain_dict_answers_are_all_written(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(block())
    app = run_host(runner, answers={"runtime": "use", "updates": "off"})

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        path = next(tmp_path.glob("answers-*.json"))
        assert json.loads(path.read_text()) == {"runtime": "use", "updates": "off"}
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


# ---- finishing ------------------------------------------------------------------------


class Recording(FakeFlowRunner):
    """Keeps a copy of each run's answers file, read while the run starts."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.answer_docs = []

    async def run(self, args, *, on_line, on_step):
        self.answer_docs.append(json.loads(Path(args[2]).read_text()))
        return await super().run(args, on_line=on_line, on_step=on_step)


@pytest.mark.parametrize("copied", [True, False])
def test_copy_for_claude_words_the_notice_by_what_the_clipboard_did(tmp_path, copied):
    """The notice claims a copy only when the engine's clipboard tools made one."""
    failed = {
        "schema": 1,
        "kind": "install-result",
        "ok": False,
        "exit_code": 1,
        "receipt": [],
        "pending": [],
        "errors": [FAILED_CARD],
    }
    runner = Recording(state_dir=tmp_path).script(
        step("docker", "failed", "EMB-21"), result(1, failed)
    )
    bridge = FakeBridge()
    bridge.clipboard_works = copied
    app = run_host(runner, bridge=bridge)
    where = "~/.local/share/embeddington/bundles/embeddington-debug-demo.md"

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, CardView))
        await press_button(pilot, app.screen, "#copy")
        await wait_until(pilot, lambda: app._notifications)
        message = [n.message for n in app._notifications][-1]
        if copied:
            assert (
                message
                == f"The bundle is on your clipboard. Give this file to your Claude: {where}"
            )
        else:
            assert message == (
                f"The bundle is saved to {where}. Copy it from there "
                "(this terminal can't reach the clipboard)."
            )

    run_app(app, scenario)


def test_failure_shows_card_and_retry_reruns(tmp_path):
    failed = {
        "schema": 1,
        "kind": "install-result",
        "ok": False,
        "exit_code": 1,
        "receipt": [],
        "pending": [],
        "errors": [FAILED_CARD],
    }
    runner = Recording(state_dir=tmp_path).script(
        step("check", "start"),
        step("check", "done"),
        step("docker", "start"),
        step("docker", "failed", "EMB-21"),
        result(1, failed),
    )
    runner.script(step("check", "start"), block())
    bridge = FakeBridge()
    answers = Answers({"runtime": "use", "updates": "on"}, {"updates"})
    app = run_host(runner, answers=answers, bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, CardView))
        screen = app.screen
        card = screen.query_one(CardView)
        assert card.card["code"] == "EMB-21"
        assert "EMB-21" in texts(card)
        assert frame(screen, 2).word == "gutter"
        assert screen.query_one("#retry", Button).display
        assert screen.query_one("#copy", Button).display
        assert not screen.query_one("#continue", Button).display

        await press_button(pilot, screen, "#copy")
        await wait_until(pilot, lambda: any(c[0] == "bundle" for c in bridge.calls))
        await wait_until(pilot, lambda: "debug bundle" in (app.clipboard or ""))

        await press_button(pilot, screen, "#retry")
        await wait_until(pilot, lambda: runner.blocked)
        assert len(runner.runs) == 2
        assert runner.answer_docs == [{"updates": "on"}, {"updates": "on"}]
        assert not screen.query(CardView)  # the old card went with the old run
        assert frame(screen, 1).word == "rolling"
        assert frame(screen, 2).word == ""  # every frame starts over
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_failure_without_a_card_still_shows_one(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(1, None))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, CardView))
        assert app.screen.query_one(CardView).card["code"] == "EMB-99"
        assert app.screen.query_one("#retry", Button).display

    run_app(app, scenario)


def test_error_document_card_is_shown(tmp_path):
    doc = {"schema": 1, "kind": "install-result", "error": FAILED_CARD}
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(1, doc))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, CardView))
        view = app.screen.query_one(CardView)
        assert view.card == FAILED_CARD  # the child's own card, not one made up here
        assert FAILED_CARD["summary"] in texts(view) and FAILED_CARD["fix"] in texts(view)

    run_app(app, scenario)


def paused_doc():
    return {
        "schema": 1,
        "kind": "install-result",
        "ok": True,
        "exit_code": 3,
        "receipt": ["Nothing else was done. Once it's installed, run this again."],
        "pending": [{"id": RUNTIME_ID, "title": "Install Colima"}],
        "errors": [],
    }


def test_paused_for_runtime_install_review_then_continue(tmp_path):
    bridge = FakeBridge()
    bridge.add_proposal(
        RUNTIME_ID, "runtime-install", "Install Colima", params={"runtime": "colima"}
    )
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(3, paused_doc()))
    app = run_host(runner, bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "#review-0"))
        screen = app.screen
        assert "Your turn: Install Colima" in texts(screen)
        assert not screen.query_one("#continue", Button).display
        assert not screen.query(CardView)

        await press_button(pilot, screen, "#review-0")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        modal = app.screen
        await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
        await press_button(pilot, modal, "#approve")
        await wait_until(pilot, lambda: app.screen is screen)
        await wait_until(pilot, lambda: screen.query_one("#continue", Button).display)
        assert "applied" in texts(screen)
        assert any(c == ("approve", (RUNTIME_ID,)) for c in bridge.calls)

        await press_button(pilot, screen, "#continue")
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        assert len(runner.runs) == 2

    run_app(app, scenario)


def approve_line(pid=RUNTIME_ID, name="embeddington"):
    return f"Waiting for you: Install Colima. Approve it in your own terminal: {name} approve {pid}"


def test_a_pause_says_so_and_points_at_its_button(tmp_path):
    """A person on a real Mac read the log's last lines and never saw the Review button."""
    bridge = FakeBridge()
    bridge.add_proposal(RUNTIME_ID, "runtime-install", "Install Colima")
    doc = paused_doc()
    doc["receipt"].insert(0, approve_line())
    output = [line(f"output {n}") for n in range(60)]
    runner = FakeFlowRunner(state_dir=tmp_path).script(*output, result(3, doc))
    app = run_host(runner, bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "#review-0"))
        await pilot.pause()
        screen = app.screen
        assert "The install is paused" in texts(screen)
        assert "Press Review" in texts(screen)
        # The button is right here: the terminal command would only send them away.
        assert "embeddington approve" not in texts(screen)
        assert "Nothing else was done." in texts(screen)
        # The log is where they are looking: its last line says where to go.
        last = [text for text in screen.query_one("#run-log", Log).lines if text][-1]
        assert "paused" in last and "Press Review, above" in last
        button = screen.query_one("#review-0", Button)
        assert button.variant == "primary"
        await wait_until(pilot, lambda: button.has_focus)  # the app moves it on a later refresh
        assert button.region.x < 4 and screen.region.contains_region(button.region)

    run_app(app, scenario)


def test_review_gets_the_focus_when_its_row_is_built_late(tmp_path, monkeypatch):
    """A busy machine builds the row after the screen's next refresh; Enter must still work."""
    build = WaitingItems._compose

    async def late(self):
        await asyncio.sleep(0.1)
        await build(self)

    monkeypatch.setattr(WaitingItems, "_compose", late)
    bridge = FakeBridge()
    bridge.add_proposal(RUNTIME_ID, "runtime-install", "Install Colima")
    app = run_host(
        FakeFlowRunner(state_dir=tmp_path).script(result(3, paused_doc())), bridge=bridge
    )

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "#review-0"))
        button = app.screen.query_one("#review-0", Button)
        await wait_until(pilot, lambda: button.has_focus, 2)

    run_app(app, scenario)


@pytest.mark.parametrize(
    ("status", "says"), [("applied", "press Continue install"), ("rejected", "stops here")]
)
def test_the_pause_says_what_comes_after_the_answer(tmp_path, status, says):
    bridge = FakeBridge()
    bridge.add_proposal(RUNTIME_ID, "runtime-install", "Install Colima")
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(3, paused_doc()))
    app = run_host(runner, bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "#review-0"))
        screen = app.screen
        assert says not in texts(screen)
        screen.query_one(WaitingItems)._apply_statuses({RUNTIME_ID: status}, {})
        await wait_until(pilot, lambda: says in texts(screen))
        assert "Press Review" not in texts(screen)

    run_app(app, scenario)


def _failing(bridge, result):
    """The bridge's approve fails as the engine's does: the change is failed, with its reason."""

    def approve(prepared, *, on_line=None):
        [proposal] = [p for p in bridge.proposals if p.id == prepared.proposal.id]
        proposal.status, proposal.result = "failed", result
        raise BridgeError(make_card("EMB-20", result, "Install it yourself."))

    bridge.approve = approve


def test_a_change_that_was_approved_and_failed_is_not_called_rejected(tmp_path):
    bridge = FakeBridge()
    bridge.add_proposal(RUNTIME_ID, "runtime-install", "Install Colima")
    _failing(bridge, "EMB-20 The download [b]stopped[/b].")
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(3, paused_doc()))
    app = run_host(runner, bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "#review-0"))
        screen = app.screen
        await press_button(pilot, screen, "#review-0")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        modal = app.screen
        await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
        await press_button(pilot, modal, "#approve")
        await wait_until(pilot, lambda: mounted(modal, "#review-card CardView"))
        await press_button(pilot, modal, "#not-now")
        says = screen.query_one("#turn-says", Static)
        await wait_until(pilot, lambda: "failed" in str(says.render()))
        assert str(says.render()) == (
            "You approved a change this install needs, but it failed: EMB-20 The download "
            "[b]stopped[/b]. Esc goes back; Install there asks for it again."
        )
        assert "rejected" not in texts(screen)
        assert not screen.query_one("#continue", Button).display

    run_app(app, scenario)


@pytest.mark.parametrize(
    ("statuses", "says", "not_says"),
    [
        (
            ("rejected", "failed"),
            ("You rejected", "it failed: Why.", "Esc goes back."),
            ("no longer", "again"),
        ),
        (("applied", "failed"), ("it failed: Why.",), ("You rejected", "Approved.")),
        (("withdrawn", "applied"), ("no longer waits",), ("You rejected", "failed", "Approved.")),
        (("pending", "failed"), ("Press Review",), ("You rejected", "it failed")),
    ],
)
def test_the_pause_tells_every_way_a_change_can_end(tmp_path, statuses, says, not_says):
    bridge = FakeBridge()
    ids = [RUNTIME_ID, "company-certificate-1"]
    for pid in ids:
        bridge.add_proposal(pid, "runtime-install", "A change")
    doc = paused_doc()
    doc["pending"] = [{"id": pid, "title": "A change"} for pid in ids]
    app = run_host(FakeFlowRunner(state_dir=tmp_path).script(result(3, doc)), bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "#review-1"))
        screen = app.screen
        ended = dict(zip(ids, statuses, strict=True))
        screen.query_one(WaitingItems)._apply_statuses(ended, dict.fromkeys(ids, "Why."))
        await pilot.pause()
        said = str(screen.query_one("#turn-says", Static).render())
        assert [part for part in says if part not in said] == []
        assert [part for part in not_says if part in said] == []

    run_app(app, scenario)


def test_the_pause_keeps_what_the_approved_change_said(tmp_path):
    """A new runtime seldom answers yet: pressing Continue install at once would only wait."""
    bridge = FakeBridge()
    bridge.add_proposal(RUNTIME_ID, "runtime-install", "Install OrbStack")
    bridge.approval_result = "Installed OrbStack. Open it once [b]first[/b]."
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(3, paused_doc()))
    app = run_host(runner, bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "#review-0"))
        screen = app.screen
        await press_button(pilot, screen, "#review-0")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        modal = app.screen
        await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
        await press_button(pilot, modal, "#approve")
        await wait_until(pilot, lambda: screen.query_one("#continue", Button).display)
        said = str(screen.query_one("#turn-says", Static).render())
        assert said == (
            "Approved. Installed OrbStack. Open it once [b]first[/b]. "
            "Press Continue install when you're ready."
        )

    run_app(app, scenario)


@pytest.mark.parametrize(
    "name",
    [
        "embeddington",
        "'/Users/jane/my code/.venv/bin/embeddington'",
        f"/{'deep/' * 120}embeddington",
    ],
    ids=["linked", "quoted-path", "path-longer-than-the-line-limit"],
)
def test_the_receipt_has_no_command_for_a_change_it_has_a_button_for(tmp_path, name):
    bridge = FakeBridge()
    bridge.add_proposal(RUNTIME_ID, "runtime-install", "Install Colima")
    doc = done_doc(exit_code=3, pending=[{"id": RUNTIME_ID, "title": "Install Colima"}])
    mine = approve_line(name=name)
    doc["receipt"] = ["embeddington is installed.", mine, approve_line("other-1")]
    events = [step(name, "done") for name in INSTALL_STEPS]
    runner = FakeFlowRunner(state_dir=tmp_path).script(*events, result(3, doc))
    app = run_host(runner, bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        shown = texts(app.screen)
        assert "embeddington is installed." in shown
        assert f"approve {RUNTIME_ID}" not in shown and "Install Colima. Approve" in shown
        assert shown.count("Approve it in your own terminal") == 1
        assert "embeddington approve other-1" in shown  # no button for this one

    run_app(app, scenario)


def test_the_receipt_shows_a_warnings_card_once():
    warning = {"code": "EMB-52", "summary": "It is missing tools.", "fix": "Reopen Claude."}
    said = [
        "A warning: the check failed.",
        "EMB-52: It is missing tools.",
        "To fix it: Reopen Claude.",
    ]
    doc = done_doc(receipt=["Updated embeddington.", *said], warnings=[warning])
    app = Host(lambda app: DoneScreen(doc, bridge=app.bridge))

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "CardView.warning"))
        text = texts(app.screen)
        assert "Updated embeddington." in text and "A warning: the check failed." in text
        assert text.count("It is missing tools.") == text.count("Reopen Claude.") == 1

    run_app(app, scenario)


def test_paused_item_left_waiting_keeps_continue_hidden(tmp_path):
    bridge = FakeBridge()
    bridge.add_proposal(RUNTIME_ID, "runtime-install", "Install Colima")
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(3, paused_doc()))
    app = run_host(runner, bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, "#review-0"))
        screen = app.screen
        await press_button(pilot, screen, "#review-0")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        await press_within(pilot, "escape")  # Not now
        await wait_until(pilot, lambda: app.screen is screen)
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()
        assert not screen.query_one("#continue", Button).display

    run_app(app, scenario)


def test_held_with_nothing_to_approve_offers_continue(tmp_path):
    doc = paused_doc()
    doc["pending"] = []
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(3, doc))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: app.screen.query_one("#continue", Button).display)
        assert "The install is paused" in texts(app.screen)
        assert "Press Review" not in texts(app.screen)
        last = [text for text in app.screen.query_one("#run-log", Log).lines if text][-1]
        assert "Continue install" in last and "above" in last

    run_app(app, scenario)


def test_finished_run_with_pending_lands_on_done_with_review(tmp_path):
    bridge = FakeBridge()
    pid = "updates-schedule-3f9a1c"
    doc = done_doc(exit_code=3, pending=[{"id": pid, "title": "Turn on nightly updates"}])
    events = [step(name, "done") for name in INSTALL_STEPS]
    runner = FakeFlowRunner(state_dir=tmp_path).script(*events, result(3, doc))
    app = run_host(runner, bridge=bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        done = app.screen
        assert "Waiting for you" in texts(done)
        assert "Turn on nightly updates" in texts(done)
        await press_button(pilot, done, "#review-0")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        modal = app.screen
        await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
        await press_button(pilot, modal, "#approve")
        await wait_until(pilot, lambda: app.screen is done)
        await wait_until(pilot, lambda: "applied" in texts(done))

    run_app(app, scenario)


def test_escape_after_a_failure_goes_back(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(1, None))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, CardView))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: app.results == ["back"])

    run_app(app, scenario)


def test_escape_while_running_does_nothing(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(step("check", "start"), block())
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "escape")
        await pilot.pause()
        await wait_until(pilot, lambda: on_top(app, RunScreen))
        assert runner.running and runner.stops == 0
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


# ---- quitting mid-install -------------------------------------------------------------


def test_quit_during_install_asks_and_stops_child(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(step("check", "start"), block())
    app = EmbeddingtonApp(FakeBridge(), runner, start="install")

    async def scenario(pilot):
        await walk_to_run(pilot, app)
        await wait_until(pilot, lambda: runner.blocked)
        run = app.screen

        # q asks; No leaves the install running and the scoreboard up.
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: on_top(app, StopConfirm))
        assert STOP_QUESTION == "The install is still running. Stop it?"
        assert STOP_QUESTION in texts(app.screen)
        assert app.screen.focused is app.screen.query_one("#no")  # a stray Enter is No
        await press_within(pilot, "enter")
        await wait_until(pilot, lambda: app.screen is run)
        assert runner.running and runner.stops == 0

        # Ctrl+C asks too; Escape is No.
        await press_within(pilot, "ctrl+c")
        await wait_until(pilot, lambda: on_top(app, StopConfirm))
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: app.screen is run)
        assert runner.running and runner.stops == 0

        # The app's own quit action (Ctrl+Q, the palette) asks as well; Yes stops it.
        await press_within(pilot, "ctrl+q")
        await wait_until(pilot, lambda: on_top(app, StopConfirm))
        await press_button(pilot, app.screen, "#yes")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        assert runner.stops == 1 and not runner.running
        assert list(tmp_path.glob("answers-*.json")) == []
        assert app.is_running  # stopping the install doesn't quit the app

        # Back on Choices with nothing running, q quits.
        await press_within(pilot, "q")

    run_app(app, scenario)
    assert app.return_code == 0


def test_choices_after_stop_keep_the_person_s_answers(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(block())
    app = EmbeddingtonApp(FakeBridge(), runner, start="install")

    async def scenario(pilot):
        await wait_until(
            pilot,
            lambda: mounted(app.screen, "#next") and not app.screen.query_one("#next").disabled,
        )
        await press_button(pilot, app.screen, "#next")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        app.screen.set_answer("updates", "off")
        await press_button(pilot, app.screen, "#install")
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: on_top(app, StopConfirm))
        await press_button(pilot, app.screen, "#yes")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen))
        choices = app.screen
        assert choices.answers["updates"] == "off"
        assert "updates" in choices.given
        await press_within(pilot, "escape")  # and Escape still goes back to what I found
        await wait_until(pilot, lambda: mounted(app.screen, "#next"))

    run_app(app, scenario)


def test_an_install_the_runner_refuses_shows_a_card_and_leaves_the_first_child_alone(tmp_path):
    """The screens start one run at a time, so only a mistake in the app gets this far."""
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home")}
    runner = FlowRunner([sys.executable, str(FAKE)], env, tmp_path / "state")
    app = EmbeddingtonApp(FakeBridge(), runner, start="install")

    async def scenario(pilot):
        lines = []
        first = asyncio.create_task(
            runner.run(["sleep"], on_line=lines.append, on_step=lambda _e: None)
        )
        try:
            await wait_until(pilot, lambda: len(lines) == 2, 10)
            await walk_to_run(pilot, app)
            await wait_until(pilot, lambda: mounted(app.screen, "#run-card CardView"))
            card = app.screen.query_one("#run-card CardView", CardView).card
            assert card["code"] == "EMB-99" and "RuntimeError" in card["summary"]
            assert list((tmp_path / "state").glob("answers-*.json")) == []
            assert runner.running and not first.done()
        finally:
            await runner.stop()
        assert (await first).exit_code == -signal.SIGTERM

    run_app(app, scenario)


def test_quit_during_install_stops_the_real_child(tmp_path):
    """The real runner and a child that sleeps: Yes leaves neither it nor its child behind."""
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home")}
    runner = FlowRunner([sys.executable, str(FAKE), "sleep"], env, tmp_path / "state")
    app = EmbeddingtonApp(FakeBridge(), runner, start="install")
    pids = {}

    def read_pids():
        runs = [s for s in app.screen_stack if isinstance(s, RunScreen)]
        for shown in runs[0].query_one("#run-log", Log).lines if runs else []:
            word, _, pid = shown.partition(" ")
            if word in ("child", "grandchild") and pid.isdigit():
                pids[word] = int(pid)
        return len(pids) == 2

    async def scenario(pilot):
        await walk_to_run(pilot, app)
        await wait_until(pilot, read_pids, 10)
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: on_top(app, StopConfirm))
        await press_button(pilot, app.screen, "#yes")
        await wait_until(pilot, lambda: on_top(app, ChoicesScreen), seconds=10)
        assert not runner.running
        assert list((tmp_path / "state").glob("answers-*.json")) == []
        await press_within(pilot, "q")

    run_app(app, scenario, timeout=30)
    assert app.return_code == 0
    for pid in pids.values():
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            pytest.fail(f"process {pid} outlived the stop")


def test_run_that_ends_while_asking_closes_the_question(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(block(), result(0, done_doc()))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "ctrl+c")
        await wait_until(pilot, lambda: on_top(app, StopConfirm))
        runner.release()
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        assert runner.stops == 0

    run_app(app, scenario)


class FinishesAnyway(FakeFlowRunner):
    """A child that finishes on its own just as the stop arrives."""

    async def stop(self):
        self.stops += 1
        self.release()


def test_run_that_finishes_as_it_is_stopped_shows_how_it_ended(tmp_path):
    runner = FinishesAnyway(state_dir=tmp_path).script(block(), result(0, done_doc()))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "ctrl+c")
        await wait_until(pilot, lambda: on_top(app, StopConfirm))
        await press_button(pilot, app.screen, "#yes")
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        assert runner.stops == 1 and app.results == []

    run_app(app, scenario)


# ---- resizing -------------------------------------------------------------------------


def test_install_survives_resize(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(
        step("check", "start"),
        block(),
        step("check", "done"),
        step("docker", "start"),
        block(),
        step("docker", "done"),
        sleep(0.05),
        result(0, done_doc()),
    )
    app = EmbeddingtonApp(FakeBridge(), runner, start="install")

    async def scenario(pilot):
        await walk_to_run(pilot, app)
        await wait_until(pilot, lambda: runner.blocked)
        run = app.screen
        await pilot.resize_terminal(70, 20)
        await wait_until(pilot, lambda: mounted(run, "SizeNotice"))
        assert "70×20" in texts(run)  # the size notice is up, over the scoreboard
        runner.release()
        await wait_until(pilot, lambda: frame(run, 2).word == "rolling")
        assert frame(run, 1).word == "strike"
        assert runner.running
        await pilot.resize_terminal(100, 32)
        await wait_until(pilot, lambda: not run.query("SizeNotice"))
        runner.release()
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        assert frame(run, 2).word == "strike"

    run_app(app, scenario)


# ---- the receipt ----------------------------------------------------------------------


def test_done_shows_the_receipt_verbatim():
    doc = done_doc(receipt=["Installed [bold]embeddington[/]\nand\x1b[2J started it."])
    app = Host(lambda _app: DoneScreen(doc))

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        shown = texts(app.screen)
        assert DONE_HEADER == "She's a real graph, man."
        assert DONE_HEADER in shown
        assert "Installed [bold]embeddington[/] and[2J started it." in shown  # one_line
        assert OPEN_AGAIN == "Open this again any time: embeddington"
        assert OPEN_AGAIN in shown
        assert "Waiting for you" in shown
        assert "Nothing waiting for you." in shown

    run_app(app, scenario)


def test_done_lands_on_control_center(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path)  # the default script: every frame, then ok
    app = EmbeddingtonApp(FakeBridge(), runner, start="install")

    async def scenario(pilot):
        await walk_to_run(pilot, app)
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        done = app.screen
        assert "embeddington is installed and running." in texts(done)
        assert done.focused is done.query_one("#control-center")
        await press_within(pilot, "enter")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert len(app.screen_stack) == 1

    run_app(app, scenario)


def test_download_size_reaches_the_lane(tmp_path):
    bridge = FakeBridge()
    runner = FakeFlowRunner(state_dir=tmp_path).script(step("graph", "start"), block())
    app = EmbeddingtonApp(bridge, runner, start="install")
    total = sum(o.baseline_size_bytes for o in bridge.offered_data)

    async def scenario(pilot):
        await walk_to_run(pilot, app)
        await wait_until(pilot, lambda: runner.blocked)
        assert app.screen.download_bytes == total
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_unreadable_releases_still_start_the_install(tmp_path):
    bridge = FakeBridge(fail={"offered_releases": "EMB-41"})
    runner = FakeFlowRunner(state_dir=tmp_path).script(block())
    app = EmbeddingtonApp(bridge, runner, start="install")

    async def scenario(pilot):
        await walk_to_run(pilot, app)
        await wait_until(pilot, lambda: runner.blocked)
        assert app.screen.download_bytes is None
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_a_late_timer_tick_after_leaving_is_harmless(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(1, None))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, CardView))
        run = app.screen
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: app.results == ["back"])
        run._tick()  # a tick that lands after the screen closed does nothing
        await asyncio.sleep(0.3)

    run_app(app, scenario)


# ---- fix round 1 ----------------------------------------------------------------------

REJECTED_RUNTIME = (
    "A container app is needed, and you said no to installing Colima earlier "
    "(runtime-install-ab12cd). Start or install one, then run this again. To be asked "
    "again, answer runtime=install:colima."
)


def test_failure_with_a_receipt_and_no_card_shows_the_engine_s_words(tmp_path):
    doc = {
        "schema": 1,
        "kind": "install-result",
        "ok": False,
        "exit_code": 1,
        "receipt": [REJECTED_RUNTIME, "The run didn't [bold]finish[/]; the output says why."],
        "pending": [],
        "errors": [],
    }
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(1, doc))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: app.screen.query_one("#retry", Button).display)
        outcome = texts(app.screen.query_one("#run-outcome"))
        assert REJECTED_RUNTIME in outcome
        assert "The run didn't [bold]finish[/]; the output says why." in outcome
        assert not app.screen.query(CardView)  # no EMB-99 bug report over the engine's words
        assert app.screen.query_one("#copy", Button).display

    run_app(app, scenario)


def test_failure_with_a_receipt_and_a_card_shows_both(tmp_path):
    doc = {
        "ok": False,
        "exit_code": 1,
        "receipt": ["To fix it: start it."],
        "errors": [FAILED_CARD],
    }
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(1, doc))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, CardView))
        assert app.screen.query_one(CardView).card["code"] == "EMB-21"
        assert "To fix it: start it." in texts(app.screen.query_one("#run-outcome"))

    run_app(app, scenario)


def test_failure_with_nothing_to_say_reads_plainly(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(1, {"ok": False, "receipt": []}))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: mounted(app.screen, CardView))
        card = app.screen.query_one(CardView).card
        assert card["code"] == "EMB-99"
        assert card["summary"] == "The install stopped before it finished (exit code 1)."

    run_app(app, scenario)


def test_hold_with_nothing_to_approve_shows_the_receipt(tmp_path):
    steps = ["Colima needs a few steps of your own:", "  brew install colima", "  colima start"]
    doc = {
        "schema": 1,
        "kind": "install-result",
        "ok": True,
        "exit_code": 3,
        "receipt": [*steps, "Start or install a container app, then run this again."],
        "pending": [],
        "errors": [],
    }
    runner = FakeFlowRunner(state_dir=tmp_path).script(result(3, doc))
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: app.screen.query_one("#continue", Button).display)
        outcome = texts(app.screen.query_one("#run-outcome"))
        assert "brew install colima" in outcome
        assert "Start or install a container app, then run this again." in outcome
        assert not app.screen.query(CardView)

    run_app(app, scenario)


def test_a_bad_step_event_never_ends_the_run(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(
        step("check", "start"),
        ("step", {"step": "check", "state": []}),
        ("step", {"step": "check", "state": {"x": 1}}),
        ("step", {"step": ["check"], "state": "done"}),
        ("step", {"step": {"a": 1}, "state": "done"}),
        ("step", {"step": "check"}),
        step("check", "done"),
        result(0, done_doc()),
    )
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, DoneScreen))
        assert runner.stops == 0

    run_app(app, scenario)


def test_frame_ignores_an_unhashable_state():
    f = Frame(1, "check")
    f.set_state([])  # never raises
    f.set_state({"a": 1})
    assert f.state is None


class SlowStop(FakeFlowRunner):
    """A stop that ends the run at once but takes a moment to finish its own work."""

    stop_finished = False

    async def stop(self):
        await super().stop()
        await asyncio.sleep(0.3)  # the group SIGKILL comes last in FlowRunner.stop
        self.stop_finished = True


def test_the_stop_finishes_before_the_screen_leaves(tmp_path):
    runner = SlowStop(state_dir=tmp_path).script(step("check", "start"), block())
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "ctrl+c")
        await wait_until(pilot, lambda: on_top(app, StopConfirm))
        await press_button(pilot, app.screen, "#yes")
        await wait_until(pilot, lambda: app.results == ["stopped"])
        assert runner.stop_finished
        await asyncio.sleep(0.4)
        assert runner.stop_finished

    run_app(app, scenario)


def test_the_log_is_bounded(tmp_path):
    runner = FakeFlowRunner(state_dir=tmp_path).script(
        *[line(f"l{i}") for i in range(2100)], block()
    )
    app = run_host(runner)

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked, seconds=10)
        log = app.screen.query_one("#run-log", Log)
        assert log.max_lines == 2000
        assert len(log.lines) <= 2000
        assert log.lines[-1] == "l2099"
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_update_mode_scoreboard_uses_the_update_steps(tmp_path):
    events = []
    for name in UPDATE_STEPS:
        events += [step(name, "start"), step(name, "done")]
    runner = FakeFlowRunner(state_dir=tmp_path).script(*events, block(), result(0, done_doc()))
    app = run_host(runner, answers=Answers({"mode": "update", "runtime": "use"}))

    async def scenario(pilot):
        await wait_until(pilot, lambda: runner.blocked)
        frames = list(app.screen.query(Frame))
        assert [f.name for f in frames] == list(UPDATE_STEPS)
        assert [f.number for f in frames] == list(range(1, len(UPDATE_STEPS) + 1))
        assert all(f.word == "strike" for f in frames)
        runner.release()
        await wait_until(pilot, lambda: on_top(app, DoneScreen))

    run_app(app, scenario)
