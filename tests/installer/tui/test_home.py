"""The control center shell and its Home tab: panels, failing reads, keys, update and bundle."""

import asyncio
import os
import signal
import sys
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from textual.widgets import Button, Static, TabbedContent

from installer import cli
from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import UPDATE_STEPS
from installer.tui.control import NAV, TAB_BUILDERS, ControlCenter
from installer.tui.control import home as home_module
from installer.tui.control.common import StopRunConfirm
from installer.tui.control.home import HomeTab, relative_time
from installer.tui.demo import DEMO_NOW, FakeBridge, FakeFlowRunner, block, line, result, step
from installer.tui.flows import FlowRunner
from installer.tui.widgets import HistorySquares
from tests.installer.tui.conftest import (
    late_card,
    mounted,
    on_top,
    press_within,
    reads_in_flight,
    ready,
    run_app,
    wait_until,
)

NAV_IDS = [
    "home",
    "data",
    "updates",
    "claude",
    "containers",
    "paths",
    "releases",
    "errors",
    "pending",
]


FAKE = Path(__file__).with_name("fake_flow.py")


@pytest.fixture(autouse=True)
def demo_clock(monkeypatch):
    """Home's relative times read the demo's fixed clock, so the words never drift."""
    monkeypatch.setattr(home_module, "now", lambda: DEMO_NOW)


def make_app(bridge=None, flows=None):
    bridge = bridge if bridge is not None else FakeBridge()
    flows = flows if flows is not None else FakeFlowRunner()
    return EmbeddingtonApp(bridge, flows, start="control"), bridge, flows


async def loaded(pilot, app):
    """Wait until every Home read has arrived and what it drew is mounted."""
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    home = app.screen.query_one(HomeTab)
    await wait_until(
        pilot, lambda: set(home.data) >= {"status", "metrics", "history", "pending", "cards"}
    )
    await wait_until(pilot, lambda: ready(home))
    return home


def texts(node):
    """Every piece of text under ``node``: statics, meters, buttons, plain."""
    parts = []
    for w in node.query("*"):
        if isinstance(w, Static):
            parts.append(str(w.render()))
        if isinstance(w, Button):
            parts.append(str(w.label))
    return "\n".join(parts)


def tab_labels(screen):
    tabs = screen.query_one(TabbedContent)
    return {nav.id: tabs.get_tab(f"tab-{nav.id}").label_text for nav in NAV}


# ---- the shell ------------------------------------------------------------------------


def test_nav_order_and_plug_in_points():
    assert [n.id for n in NAV] == NAV_IDS
    assert "home" in TAB_BUILDERS and "releases" in TAB_BUILDERS


def test_unbuilt_tabs_are_labelled_placeholders(monkeypatch):
    monkeypatch.delitem(TAB_BUILDERS, "releases")  # every tab is built now: pretend one is not
    app, _, _ = make_app()

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        screen = app.screen
        assert isinstance(screen, ControlCenter)
        pane = screen.query_one("#tab-releases")
        assert "isn't built yet" in texts(pane)

    run_app(app, scenario)


def test_finding_the_tabs_does_not_walk_the_screen():
    """The footer's ``check_action`` finds the tabs on every redraw: no DOM query there.

    One ``query`` per pane walked the whole screen; under coverage on a 2-core runner that
    kept the app busy after every key press, so each press ran Textual's idle wait to its
    1 s cap and the suite timed out.
    """
    app, _, _ = make_app()

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        screen = app.screen

        def no_query(*args, **kwargs):
            raise AssertionError("_tab_widgets walked the DOM")

        screen.query = no_query  # shadows the method on this one screen
        try:
            found = screen._tab_widgets()
        finally:
            del screen.query
        panes = [screen.query_one(f"#tab-{n.id}") for n in NAV]
        assert found == [pane.children[0] for pane in panes]
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_tab_digits_switch_under_timeout():
    app, _, _ = make_app()

    async def scenario(pilot):
        await loaded(pilot, app)
        tabs = app.screen.query_one(TabbedContent)
        for n, nav_id in enumerate(NAV_IDS, start=1):
            await press_within(pilot, str(n))
            assert tabs.active == f"tab-{nav_id}", n
        await press_within(pilot, "1")
        assert tabs.active == "tab-home"
        await press_within(pilot, "p")
        assert tabs.active == "tab-pending"

    run_app(app, scenario)


# ---- Home shows words, meters and counts ----------------------------------------------


def test_home_shows_words_meters_and_counts():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        home = await loaded(pilot, app)
        stack = texts(home.query_one("#panel-stack"))
        for word in ("container runtime", "qdrant", "arango", "embed", "running"):
            assert word in stack
        assert "1.7G/2G HIGH" in stack  # 1690 MiB of 2048 MiB is over 80%
        assert "memory 912M, no limit" in stack and "memory 640M, no limit" in stack
        assert stack.count("runtime memory") == 1 and "16G, shared by every container" in stack
        assert "embeddington_qdrant_data" in stack and "35.4G" in stack
        kg = texts(home.query_one("#panel-kg"))
        assert "1,216,359" in kg and "281,756" in kg and "885,303" in kg  # summed over three
        for name in ("australia", "yokohama", "zurich"):
            assert name in kg
        claude = texts(home.query_one("#panel-claude"))
        assert "registered" in claude and "not wired" in claude
        assert "registered (see /mcp)" in claude  # where to look for it in Claude Code
        assert "OK" in claude and ".venv/bin/python" in claude
        assert "1 hour ago" in claude  # 08:12 against the 09:30 demo clock
        updates = texts(home.query_one("#panel-updates"))
        assert "3 hours ago" in updates and "fresh" in updates
        assert "every night at 06:00" in updates
        runs = home.query_one("#panel-runs").query_one(HistorySquares)
        assert runs.text.count("✕") == 1 and runs.text.count("◆") == 1
        assert runs.text.endswith("■") is True and len(runs.text) == 12
        growth = texts(home.query_one("#panel-growth"))
        assert "█" in growth and "281,756" in growth
        notices = texts(home.query_one("#notices"))
        assert "1 error · 1 waiting for you" in notices
        assert "embeddington-setup --desktop" in notices
        assert tab_labels(app.screen)["errors"] == "Errors (1)"
        assert tab_labels(app.screen)["pending"] == "Pending (1)"
        assert tab_labels(app.screen)["home"] == "Home"

    run_app(app, scenario)


def test_home_says_when_claude_code_cant_connect():
    bridge = FakeBridge()
    bridge.status_data["claude"]["code_connected"] = False
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        row = home.query("#panel-claude .line").first()
        assert "registered, can't connect" in str(row.render()) and row.has_class("w-bad")

    run_app(app, scenario)


def test_home_shows_claude_on_windows():
    bridge = FakeBridge()
    windows = {"code": "out of date", "code_says": "Ubuntu, user me, /old", "desktop": "registered"}
    bridge.status_data["claude"].update(desktop="unsupported", windows=windows)
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        claude = texts((await loaded(pilot, app)).query_one("#panel-claude"))
        assert "Code on Windows   out of date: it runs Ubuntu, user me, /old" in claude
        assert "Desktop on Windows registered, never connected" in claude
        assert "unsupported" not in claude

    run_app(app, scenario)


def test_the_notices_line_pluralises_errors():
    """One card reads ``1 error``; two read ``2 errors``."""
    from installer.tui.control.home import _errors

    assert [_errors(n) for n in (0, 1, 2)] == ["0 errors", "1 error", "2 errors"]
    bridge = FakeBridge()
    bridge.cards_data = [dict(bridge.cards_data[0]), dict(bridge.cards_data[0])]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert "2 errors" in texts(home.query_one("#notices"))

    run_app(app, scenario)


def test_empty_counts_leave_the_tab_labels_plain():
    bridge = FakeBridge()
    bridge.proposals = []
    bridge.cards_data = []
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert tab_labels(app.screen)["errors"] == "Errors"
        assert tab_labels(app.screen)["pending"] == "Pending"
        assert "0 errors · 0 waiting for you" in texts(home.query_one("#notices"))

    run_app(app, scenario)


def test_an_unknown_runtime_memory_has_no_line():
    bridge = FakeBridge()
    bridge.metrics_data["mem_total_bytes"] = None
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert "runtime memory" not in texts(home.query_one("#panel-stack"))

    run_app(app, scenario)


def test_a_down_service_and_an_unknown_volume_say_so():
    bridge = FakeBridge()
    bridge.status_data["stack"]["arango"] = "down"
    bridge.metrics_data["services"][1] = {
        "name": "arango",
        "state": "down",
        "mem_used_bytes": None,
        "mem_limit_bytes": None,
        "cpu_percent": None,
    }
    bridge.metrics_data["volumes"][0]["bytes"] = None
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        stack = texts(home.query_one("#panel-stack"))
        assert "down" in stack
        assert "embeddington_qdrant_data —" in stack

    run_app(app, scenario)


def test_arango_401_in_metrics_shows_the_emb_33_card():
    bridge = FakeBridge()
    bridge.metrics_data["graph"] = None
    bridge.metrics_data["unavailable"] = {
        "graph": {
            "code": "EMB-33",
            "summary": "The graph store refused the password.",
            "fix": "Set ARANGO_ROOT_PASSWORD in consumer/.env.",
            "fix_command": "embeddington check",
            "evidence": None,
        }
    }
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        kg = texts(home.query_one("#panel-kg"))
        assert "EMB-33" in kg and "refused the password" in kg
        assert "running" in texts(home.query_one("#panel-stack"))

    run_app(app, scenario)


CASES = [
    # failing read, panel that shows its card, text that must still render elsewhere
    ("status", "#panel-stack", {"#panel-kg": "1,216,359", "#panel-runs": "■"}),
    ("metrics", "#panel-kg", {"#panel-stack": "qdrant", "#panel-claude": "registered"}),
    ("history", "#panel-runs", {"#panel-kg": "1,216,359", "#panel-updates": "fresh"}),
    ("pending", "#notes-counts", {"#panel-kg": "1,216,359", "#panel-claude": "registered"}),
    ("cards", "#notes-counts", {"#panel-kg": "1,216,359", "#panel-runs": "■"}),
]


@pytest.mark.parametrize("method,panel,others", CASES, ids=[c[0] for c in CASES])
def test_home_survives_each_failing_read(method, panel, others):
    app, bridge, _ = make_app(FakeBridge(fail={"status": None}))
    bridge.fail[method] = "EMB-21"

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert "EMB-21" in texts(home.query_one(panel))
        for other, expected in others.items():
            assert expected in texts(home.query_one(other)), (method, other)
        assert "Traceback" not in texts(home)

    run_app(app, scenario)


LATE = [
    # section, what hung, what the panel says with its card, what it doesn't say
    ("stack", ("docker", "info"), {"docker": "unknown"}, "EMB-21", "not answering"),
    ("claude", ("claude", "mcp", "get"), {"code": "unknown"}, "EMB-52", "not registered"),
    ("updates", ("crontab", "-l"), {"schedule": "unknown"}, "EMB-62", "no schedule"),
]


@pytest.mark.parametrize("section,hung,fields,code,wrong", LATE, ids=[c[0] for c in LATE])
def test_home_shows_the_card_of_what_did_not_answer_in_time(section, hung, fields, code, wrong):
    bridge = FakeBridge()
    bridge.status_data[section].update(fields)
    bridge.status_data["unavailable"] = {section: late_card(*hung)}
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        for name in ("stack", "claude", "updates"):
            panel = texts(home.query_one(f"#panel-{name}"))
            assert (code in panel) is (name == section)
        shown = texts(home.query_one(f"#panel-{section}"))
        assert "unknown" in shown and wrong not in shown
        assert "within 30 seconds" in shown and "try again in a few minutes" in shown

    run_app(app, scenario)


@pytest.mark.parametrize("status_too", [True, False])
def test_home_says_once_that_the_runtime_did_not_answer(status_too):
    """Both documents ask it, and in the metrics two sections do. That is one thing to know."""
    bridge = FakeBridge()
    if status_too:
        bridge.status_data["unavailable"] = {"stack": late_card("docker", "info")}
    bridge.metrics_data["services"] = bridge.metrics_data["volumes"] = None
    card = late_card("docker", "stats")
    bridge.metrics_data["unavailable"] = {"services": card, "volumes": card}
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        shown = texts(home.query_one("#panel-stack"))
        assert shown.count("The container runtime didn't answer") == 1
        assert ("docker info" in shown) is status_too

    run_app(app, scenario)


@pytest.mark.parametrize("odd", ["CANARY", {"stack": "CANARY", "claude": 7}, None])
def test_odd_unavailable_values_show_nothing_and_break_nothing(odd):
    bridge = FakeBridge()
    bridge.status_data["unavailable"] = odd
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert "EMB-99" not in texts(home) and "CANARY" not in texts(home)

    run_app(app, scenario)


def test_a_plain_runtime_error_is_a_card_not_a_traceback():
    class Broken(FakeBridge):
        def metrics(self):
            raise RuntimeError("CANARY boom")

    app, _, _ = make_app(Broken())

    async def scenario(pilot):
        home = await loaded(pilot, app)
        kg = texts(home.query_one("#panel-kg"))
        assert "EMB-99" in kg and "RuntimeError" in kg
        assert "CANARY" not in texts(home)

    run_app(app, scenario)


# ---- the retiring-feed notice ---------------------------------------------------------


@pytest.mark.parametrize(
    "install,retires,shown",
    [
        ("single-release", "2027-03-01", True),
        ("single-release", None, False),
        ("releases", "2027-03-01", False),
    ],
)
def test_retires_notice_only_on_single_release_with_date(install, retires, shown):
    bridge = FakeBridge()
    bridge.status_data["releases"]["install"] = install
    bridge.retires_on_value = retires
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        notices = texts(home.query_one("#notices"))
        text = "This install's release feed retires on 2027-03-01. Move to all releases…"
        assert (text in notices) is shown
        assert bool(home.query("#retire-open")) is shown
        if shown:
            await press_within(pilot, "tab")  # keyboard path: focus is reachable
            home.query_one("#retire-open", Button).press()
            tabs = app.screen.query_one(TabbedContent)
            await wait_until(pilot, lambda: tabs.active == "tab-releases")

    run_app(app, scenario)


def test_no_releases_block_counts_as_single_release():
    bridge = FakeBridge()
    del bridge.status_data["releases"]
    bridge.retires_on_value = "2027-03-01"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert "retires on 2027-03-01" in texts(home.query_one("#notices"))

    run_app(app, scenario)


# ---- the notice about the ports ----------------------------------------------------------

PORTS_NOTICE = {"id": "local-ports", "text": "the status command's wording, with commands"}


def test_the_ports_notice_leads_to_the_switch():
    bridge = FakeBridge()
    bridge.status_data["notices"] = [PORTS_NOTICE]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        notices = texts(home.query_one("#notices"))
        assert "Only this computer can connect to embeddington's databases now." in notices
        assert PORTS_NOTICE["text"] not in notices  # the app has buttons, not commands
        home.query_one("#ports-open", Button).press()
        tabs = app.screen.query_one(TabbedContent)
        await wait_until(pilot, lambda: tabs.active == "tab-containers")

    run_app(app, scenario)


def test_keep_it_this_way_saves_the_choice_and_the_notice_goes():
    bridge = FakeBridge()
    bridge.status_data["notices"] = [PORTS_NOTICE]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        bridge.status_data["notices"] = []  # what the engine says once a choice is saved
        home.query_one("#ports-keep", Button).press()
        await wait_until(pilot, lambda: not home.query("#ports-keep"))
        asked = [c for c in bridge.calls if c[0] == "set_setting"]
        assert asked == [("set_setting", ("stack.network_access", "off"))]
        assert app.screen is not None and not home.query("#ports-open")

    run_app(app, scenario)


def test_a_choice_that_cannot_be_saved_says_so_and_the_notice_stays():
    bridge = FakeBridge()
    bridge.status_data["notices"] = [PORTS_NOTICE]
    bridge.queue("set_setting", "EMB-82")
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        home.query_one("#ports-keep", Button).press()
        await wait_until(pilot, lambda: "EMB-82" in str([n.message for n in app._notifications]))
        await wait_until(pilot, lambda: not home.query_one("#ports-keep", Button).disabled)

    run_app(app, scenario)


@pytest.mark.parametrize("odd", [None, "text", [3, {"id": "local-ports-2"}, {"text": "x"}]])
def test_odd_or_unknown_notices_show_nothing_and_break_nothing(odd):
    bridge = FakeBridge()
    bridge.status_data["notices"] = odd
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert not home.query("#ports-keep")

    run_app(app, scenario)


# ---- text from files is never markup --------------------------------------------------


def test_untrusted_text_shows_literally():
    bridge = FakeBridge()
    bridge.status_data["fix"] = ["Run [bold]this[/] and [link=x]that[/link]"]
    bridge.status_data["releases"]["held"] = ["[red]zurich[/]"]
    bridge.metrics_data["graph"][0]["release"] = "[/]boom"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        notices = texts(home.query_one("#notices"))
        assert "Run [bold]this[/] and [link=x]that[/link]" in notices
        assert "[/]boom" in texts(home.query_one("#panel-kg"))

    run_app(app, scenario)


# ---- relative time --------------------------------------------------------------------


def test_relative_time_words():
    now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
    assert relative_time("2026-12-12T11:59:40+00:00", now=now) == "just now"
    assert relative_time("2026-12-12T11:59:00+00:00", now=now) == "1 minute ago"
    assert relative_time("2026-12-12T11:00:00+00:00", now=now) == "1 hour ago"
    assert relative_time("2026-12-12T07:00:00Z", now=now) == "5 hours ago"
    assert relative_time("2026-12-10T12:00:00+00:00", now=now) == "2 days ago"
    assert relative_time("2026-12-13T12:00:00+00:00", now=now) == "just now"
    assert relative_time("not a time", now=now) is None
    assert relative_time(None, now=now) is None


# ---- refresh: r, no pile-up, late results ---------------------------------------------


class SlowStatus(FakeBridge):
    """A bridge whose status read waits for ``gate``."""

    def __init__(self):
        super().__init__()
        self.gate = threading.Event()
        self.status_started = threading.Event()
        self.status_reads = 0

    def status(self):
        self.status_reads += 1
        self.status_started.set()
        self.gate.wait(5)
        return super().status()


def test_refresh_never_piles_up_reads():
    bridge = SlowStatus()
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        await wait_until(pilot, bridge.status_started.is_set)
        for _ in range(5):
            await press_within(pilot, "r")
        # Nothing more may start: a time window on purpose, not a wait for an event.
        await pilot.pause(0.1)
        # Home's, Updates', Claude's and Releases' first reads are in flight: nothing else started
        assert bridge.status_reads == 4
        bridge.gate.set()
        home = await loaded(pilot, app)
        await wait_until(pilot, lambda: not home._inflight)
        # five presses while reading collapse to one more read per tab
        assert bridge.status_reads == 8

    run_app(app, scenario)


def test_r_reads_everything_again():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await wait_until(pilot, lambda: not home._inflight)
        before = len(bridge.calls)
        await press_within(pilot, "r")
        await wait_until(pilot, lambda: len(bridge.calls) >= before + 5)
        await wait_until(pilot, lambda: not home._inflight)
        names = [n for n, _ in bridge.calls[before:]]
        for name in ("status", "metrics", "history", "pending", "cards"):
            assert name in names

    run_app(app, scenario)


def test_a_late_read_after_home_is_gone_does_nothing():
    bridge = SlowStatus()
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        await wait_until(pilot, bridge.status_started.is_set)
        home = app.screen.query_one(HomeTab)
        await home.remove()
        bridge.gate.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.is_running  # nothing raised

    run_app(app, scenario)


# ---- update now (u), health check (c), copy for Claude (b) -----------------------------


def scripted_update(pause):
    events = []
    for name in UPDATE_STEPS:
        events += [step(name, "start"), line(f"{name}: working")]
        if name == "stack":
            events += [block()] if pause else []
        events += [step(name, "done")]
    doc = {
        "schema": 1,
        "kind": "update-result",
        "ok": True,
        "exit_code": 0,
        "receipt": ["Everything is up to date."],
        "errors": [],
    }
    return events + [result(0, doc)]


def test_u_runs_update_child_and_refreshes():
    runner = FakeFlowRunner([scripted_update(pause=True)])
    app, bridge, _ = make_app(flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await wait_until(pilot, lambda: not home._inflight)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        assert runner.runs == [["update", "--yes", "--json"]]
        panel = texts(home.query_one("#run-panel"))
        for name in UPDATE_STEPS:
            assert name in panel
        assert "╳ code" in panel and "● stack" in panel and "· graph" in panel
        statuses = sum(1 for n, _ in bridge.calls if n == "status")
        await press_within(pilot, "u")  # one child at a time: a second u does nothing
        assert runner.runs == [["update", "--yes", "--json"]]
        runner.release()
        await wait_until(pilot, lambda: not runner.running)
        await wait_until(pilot, lambda: sum(1 for n, _ in bridge.calls if n == "status") > statuses)
        panel = texts(home.query_one("#run-panel"))
        assert "╳ receipt" in panel and "Everything is up to date." in panel

    run_app(app, scenario)


def test_a_run_the_runner_refuses_shows_a_card_and_leaves_the_first_child_alone(tmp_path):
    """The tabs start one run at a time, so only a mistake in the app gets this far."""
    env = {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path / "home")}
    runner = FlowRunner([sys.executable, str(FAKE)], env, tmp_path / "state")
    app, _bridge, _ = make_app(flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        lines = []
        first = asyncio.create_task(
            runner.run(["sleep"], on_line=lines.append, on_step=lambda _e: None)
        )
        try:
            await wait_until(pilot, lambda: len(lines) == 2, 10)
            await press_within(pilot, "u")
            await wait_until(pilot, lambda: mounted(home, "#run-result CardView"))
            panel = texts(home.query_one("#run-panel"))
            assert "EMB-99" in panel and "RuntimeError" in panel
            assert not home.flow_running  # the tab is free again
            assert runner.running and not first.done()
        finally:
            await runner.stop()
        assert (await first).exit_code == -signal.SIGTERM

    run_app(app, scenario)


def test_a_failed_update_shows_its_card():
    card = {
        "code": "EMB-41",
        "summary": "The graph download stopped part way.",
        "fix": "Check your internet connection.",
        "fix_command": "embeddington update",
        "evidence": None,
    }
    doc = {"ok": False, "errors": [card], "receipt": []}
    runner = FakeFlowRunner(
        [[step("code", "start"), step("code", "failed", "EMB-41"), result(1, doc)]]
    )
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: "EMB-41" in texts(home.query_one("#run-panel")))
        assert "✕ code" in texts(home.query_one("#run-panel"))

    run_app(app, scenario)


@pytest.mark.parametrize("code", [0, 1, 3])
def test_an_updates_warning_has_its_card(code):
    warning = {"code": "EMB-52", "summary": "It is missing tools.", "fix": "Reopen Claude."}
    failed = {"code": "EMB-41", "summary": "The download stopped.", "fix": "Try again."}
    doc = {"receipt": ["Data: new"], "errors": [failed] if code == 1 else [], "warnings": [warning]}
    app, _, _ = make_app(flows=FakeFlowRunner([[result(code, doc)]]))

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: mounted(home, "#run-result CardView.warning"))
        panel = texts(home.query_one("#run-panel"))
        assert "EMB-52" in panel and "Fix: Reopen Claude." in panel
        assert ("EMB-41" in panel) == (code == 1)
        assert len(home.query("#run-result CardView.warning")) == 1

    run_app(app, scenario)


def test_a_paused_update_points_at_pending():
    doc = {"ok": False, "waiting": True, "errors": [], "receipt": ["A change is waiting."]}
    runner = FakeFlowRunner([[step("updates", "waiting"), result(3, doc)]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: "waiting for you" in texts(home.query_one("#run-panel")))
        assert "◆ updates" in texts(home.query_one("#run-panel"))

    run_app(app, scenario)


def test_a_bad_step_event_does_not_end_the_run():
    script = [
        ("step", {"step": ["x"], "state": "done"}),
        ("step", {"step": "code", "state": {"a": 1}}),
        ("step", {"step": "code", "state": "melted"}),
        step("code", "done"),
        result(0, {"ok": True, "errors": [], "receipt": ["done."]}),
    ]
    runner = FakeFlowRunner([script])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: "done." in texts(home.query_one("#run-panel")))
        assert "╳ code" in texts(home.query_one("#run-panel"))

    run_app(app, scenario)


def test_c_runs_check_and_shows_rows_with_words():
    doc = {
        "schema": 1,
        "healthy": False,
        "preflight": [{"name": "Python", "ok": True, "detail": "3.12"}],
        "rows": [
            {"name": "Stack", "ok": False, "detail": "arango is down"},
            {"name": "Cron", "ok": False, "detail": "couldn't check", "unknown": True},
            {"name": "[bold]Claude[/]", "ok": True, "detail": "registered"},
        ],
    }
    runner = FakeFlowRunner([[result(1, doc)]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await press_within(pilot, "c")
        await wait_until(pilot, lambda: "arango is down" in texts(home.query_one("#run-panel")))
        assert runner.runs == [["check", "--json"]]
        panel = texts(home.query_one("#run-panel"))
        assert "OK" in panel and "WARN" in panel and "failed" in panel
        assert "[bold]Claude[/]" in panel
        assert "checks need attention" in panel

    run_app(app, scenario)


def test_a_healthy_check_says_so():
    doc = {
        "schema": 1,
        "healthy": True,
        "preflight": [],
        "rows": [{"name": "A", "ok": True, "detail": "fine"}],
    }
    runner = FakeFlowRunner([[result(0, doc)]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await press_within(pilot, "c")
        await wait_until(pilot, lambda: "All checks passed" in texts(home.query_one("#run-panel")))

    run_app(app, scenario)


def test_default_demo_check_run_is_healthy():
    app, _, runner = make_app()

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await press_within(pilot, "c")
        await wait_until(pilot, lambda: "All checks passed" in texts(home.query_one("#run-panel")))

    run_app(app, scenario)


def test_q_during_an_update_asks_and_yes_stops_it():
    runner = FakeFlowRunner([scripted_update(pause=True)])
    app, bridge, _ = make_app(flows=runner)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: on_top(app, StopRunConfirm))
        assert app.is_running and app.screen.__class__.__name__ == "StopRunConfirm"
        await press_within(pilot, "escape")  # No
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert runner.running and runner.stops == 0
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: on_top(app, StopRunConfirm))
        before = len(bridge.calls)
        app.screen.query_one("#yes", Button).press()
        await wait_until(pilot, lambda: not runner.running)
        assert runner.stops == 1
        await wait_until(pilot, lambda: "stopped" in texts(home.query_one("#run-panel")))
        # The run's end makes every tab read again; let those reads land before the app
        # closes (a read landing mid-teardown trips a NoMatches in the Data and Updates tabs).
        await wait_until(pilot, lambda: len(bridge.calls) > before and not reads_in_flight(app))

    run_app(app, scenario)


def test_b_writes_and_copies_bundle(monkeypatch):
    app, bridge, _ = make_app()
    copied = []
    monkeypatch.setattr(app, "copy_to_clipboard", lambda text: copied.append(text))

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "b")
        await wait_until(pilot, lambda: copied)
        assert ("bundle", ()) in bridge.calls
        assert "embeddington debug bundle" in copied[0]
        messages = [n.message for n in app._notifications]
        path = "~/.local/share/embeddington/bundles/embeddington-debug-demo.md"
        assert f"Debug bundle saved to {path} and copied for Claude." in messages

    run_app(app, scenario)


def test_b_does_not_claim_a_copy_the_clipboard_tools_could_not_make(monkeypatch):
    bridge = FakeBridge()
    bridge.clipboard_works = False
    app, bridge, _ = make_app(bridge)

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "b")
        path = "~/.local/share/embeddington/bundles/embeddington-debug-demo.md"
        want = (
            f"Debug bundle saved to {path}. Copy it from there "
            "(this terminal can't reach the clipboard)."
        )
        await wait_until(pilot, lambda: any(n.message == want for n in app._notifications))
        assert not any("copied for Claude" in n.message for n in app._notifications)

    run_app(app, scenario)


def test_b_failure_is_a_card_notice_not_a_crash(monkeypatch):
    app, bridge, _ = make_app(FakeBridge(fail={"bundle": "EMB-21"}))
    copied = []
    monkeypatch.setattr(app, "copy_to_clipboard", lambda text: copied.append(text))

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "b")
        await wait_until(pilot, lambda: any("EMB-21" in n.message for n in app._notifications))
        assert copied == []

    run_app(app, scenario)


def test_the_run_keys_only_work_on_home():
    app, bridge, runner = make_app()

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "2")
        await press_within(pilot, "u", "c", "b")
        # Nothing may start: a time window on purpose, not a wait for an event.
        await pilot.pause(0.1)
        assert runner.runs == [] and ("bundle", ()) not in bridge.calls

    run_app(app, scenario)


@pytest.mark.parametrize("key, tab", [("p", "pending"), ("3", "updates")])
def test_a_tabs_key_works_while_a_button_is_selected(key, tab):
    """As after **Update now**, whose result says "Press p to open Pending"."""
    app, _, _ = make_app()

    async def scenario(pilot):
        home = await loaded(pilot, app)
        button = home.query_one("#check", Button)
        await wait_until(pilot, lambda: not reads_in_flight(app))
        button.focus()
        await wait_until(pilot, lambda: app.focused is button)
        await press_within(pilot, key)
        # It opened and went back a moment later: wait for the selection to leave the button.
        await wait_until(pilot, lambda: app.focused is not button)
        await pilot.pause()
        assert app.screen.query_one(TabbedContent).active == f"tab-{tab}"

    run_app(app, scenario)


def test_buttons_do_what_the_keys_do():
    app, bridge, runner = make_app()

    async def scenario(pilot):
        home = await loaded(pilot, app)
        labels = [str(b.label) for b in home.query("#home-buttons Button")]
        assert labels == ["Update now", "Health check", "Repair", "Copy for Claude"]
        home.query_one("#check", Button).press()
        await wait_until(pilot, lambda: runner.runs == [["check", "--json"]])

    run_app(app, scenario)


def test_flow_finishing_refreshes_other_tabs_too(monkeypatch):
    seen = []

    class Tab(Static):
        def refresh_data(self):
            seen.append("refreshed")

    # monkeypatch puts the real builder back (a bare assignment and `del` removed it for good).
    monkeypatch.setitem(TAB_BUILDERS, "data", lambda cc: Tab("data"))
    app, _, runner = make_app()

    async def scenario(pilot):
        await loaded(pilot, app)
        await wait_until(pilot, lambda: len(seen) >= 1)  # the first read on mount
        before = len(seen)
        await press_within(pilot, "c")
        await wait_until(pilot, lambda: len(seen) > before)  # and again once the flow ends

    run_app(app, scenario)


def test_a_plugged_in_tab_replaces_its_placeholder_and_counts_reach_the_labels(monkeypatch):
    from installer.tui.control import CountsChanged

    # monkeypatch puts the real builder back: a bare assignment and `del` left the Errors tab
    # unbuilt for every test that ran after this one in the same process.
    monkeypatch.setitem(TAB_BUILDERS, "errors", lambda cc: Static("the errors tab"))
    app, _, _ = make_app()

    async def scenario(pilot):
        await loaded(pilot, app)
        assert "isn't built yet" not in texts(app.screen.query_one("#tab-errors"))
        app.screen.post_message(CountsChanged(errors=7, pending=None))
        await wait_until(pilot, lambda: tab_labels(app.screen)["errors"] == "Errors (7)")
        assert tab_labels(app.screen)["pending"] == "Pending (1)"  # None leaves it alone
        app.screen.post_message(CountsChanged(errors=0, pending=0))
        await wait_until(pilot, lambda: tab_labels(app.screen)["errors"] == "Errors")
        assert tab_labels(app.screen)["pending"] == "Pending"

    run_app(app, scenario)


def test_home_fits_the_smallest_window_and_scrolls():
    app, _, _ = make_app()

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert not app.screen.query("SizeNotice")
        assert home.virtual_size.width <= 80
        for key in ("pagedown", "end", "home"):
            await press_within(pilot, key)

    run_app(app, scenario, size=(80, 24))


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2020-01-01 [bold]soon", None),
        ("soon", None),
        ("", None),
        (20270301, None),
        (["2027-03-01"], None),
        ("2026-12-11", "This install's release feed retired on 2026-12-11. Move to all releases…"),
        ("2026-12-12", "This install's release feed retired on 2026-12-12. Move to all releases…"),
        ("2026-12-13", "This install's release feed retires on 2026-12-13. Move to all releases…"),
        (
            " 2027-03-01\n",
            "This install's release feed retires on 2027-03-01. Move to all releases…",
        ),
    ],
)
def test_retire_notice_only_for_a_real_date(value, expected):
    assert home_module.retire_notice(value, today=datetime(2026, 12, 12).date()) == expected


@pytest.mark.parametrize("day", ["2027-03-09", "2027-03-10", "2027-03-11"])
def test_retire_notice_agrees_with_the_health_check_on_whether_the_day_has_come(day):
    today = date.fromisoformat(day)
    notice = home_module.retire_notice("2027-03-10", today=today)
    assert ("retired on" in notice) == cli._feed_ended("2027-03-10", today)


@pytest.fixture
def in_zone(monkeypatch):
    """Put this process in a time zone, by its POSIX name, and back in its own afterwards."""

    def put(name):
        monkeypatch.setenv("TZ", name)
        time.tzset()

    yield put
    monkeypatch.undo()  # the zone from before first, then read it
    time.tzset()


@pytest.mark.parametrize(
    "zone, instant, verb",
    [
        # 23:30 the evening before the last day, eight hours west: 07:30 of that day in UTC.
        ("WEST8", datetime(2027, 3, 10, 7, 30, tzinfo=timezone.utc), "retires"),
        # 00:30 of the last day, nine hours east: 15:30 the day before in UTC.
        ("EAST-9", datetime(2027, 3, 9, 15, 30, tzinfo=timezone.utc), "retired"),
    ],
)
def test_the_feeds_last_day_comes_with_the_date_where_the_person_is(
    monkeypatch, in_zone, zone, instant, verb
):
    """In the app's notice and in the command's receipt and health check alike."""

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    in_zone(zone)
    monkeypatch.setattr(home_module, "now", lambda: instant)
    monkeypatch.setattr(cli, "datetime", Clock)
    ended = verb == "retired"
    assert f"feed {verb} on 2027-03-10" in home_module.retire_notice("2027-03-10")
    assert cli._feed_ended("2027-03-10") == ended
    line = cli._retiring_line({"mode": "diffs", "retires_on": "2027-03-10"})
    assert ("stopped updating" in line) == ended


def test_malformed_retire_date_shows_no_notice_and_a_past_one_says_retired(monkeypatch):
    bridge = FakeBridge()
    bridge.status_data["releases"]["install"] = "single-release"
    bridge.retires_on_value = "2020-01-01 [bold]soon"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert "retire" not in texts(home.query_one("#notices"))
        assert not home.query("#retire-open")

    run_app(app, scenario)

    bridge = FakeBridge()
    bridge.status_data["releases"]["install"] = "single-release"
    bridge.retires_on_value = "2026-01-01"
    app, _, _ = make_app(bridge)

    async def past(pilot):
        home = await loaded(pilot, app)
        assert "feed retired on 2026-01-01. Move" in texts(home.query_one("#notices"))
        assert home.query("#retire-open")

    run_app(app, past)


def test_a_retires_on_failure_hides_the_notice_quietly():
    bridge = FakeBridge(fail={"retires_on": "EMB-21"})
    bridge.status_data["releases"]["install"] = "single-release"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert "retire" not in texts(home.query_one("#notices"))
        assert "EMB-21" not in texts(home)

    run_app(app, scenario)


def test_odd_history_entries_never_read_as_ok():
    bridge = FakeBridge()
    bridge.history_data = [
        {"ok": "false"},
        {},
        {"started": None},
        {"ok": None},
        {"ok": True},
        {"ok": True, "waiting": True},
    ]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        assert home.query_one("#panel-runs").query_one(HistorySquares).text == "◆■✕✕✕✕"

    run_app(app, scenario)


def test_b_with_a_plain_exception_is_a_card_notice(monkeypatch):
    class Broken(FakeBridge):
        def bundle(self):
            raise RuntimeError("CANARY boom")

    app, _, _ = make_app(Broken())

    async def scenario(pilot):
        await loaded(pilot, app)
        await press_within(pilot, "b")
        await wait_until(pilot, lambda: any("EMB-99" in n.message for n in app._notifications))
        assert not any("CANARY" in n.message for n in app._notifications)

    run_app(app, scenario)


@pytest.mark.parametrize("server, noted", [("this install", False), ("unknown", True)])
def test_home_notes_a_desktop_connection_that_names_no_install(server, noted):
    bridge = FakeBridge()
    bridge.status_data["claude"].update(
        desktop="connected 2026-12-12T07:30:00+00:00", desktop_server=server
    )
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        home = await loaded(pilot, app)
        panel = home.query_one("#claude-body")
        assert "connected 2026" in texts(panel)
        said = [str(w.render()) for w in panel.query(".note")]
        assert said == (["I can't tell to which embeddington."] if noted else [])

    run_app(app, scenario)
