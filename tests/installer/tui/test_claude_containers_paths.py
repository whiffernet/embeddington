"""The Claude, Containers and Paths tabs: words, the check child, Desktop, logs, folders, cards."""

import pytest
from textual.widgets import Button, Input, Log, Select, Static, Switch

from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import make_card
from installer.tui.control import TAB_BUILDERS, ControlCenter
from installer.tui.control import common as common_module
from installer.tui.control.claude import ClaudeTab
from installer.tui.control.common import StopRunConfirm
from installer.tui.control.containers import ContainersTab
from installer.tui.control.paths import PathsTab
from installer.tui.demo import DEMO_NOW, FakeBridge, FakeFlowRunner, block, result
from installer.tui.review import ReviewModal
from installer.tui.widgets import CardView, StateWord
from tests.installer.tui.conftest import (
    focus_and_press,
    late_card,
    mounted,
    on_top,
    press_within,
    reads_in_flight,
    ready,
    run_app,
    wait_until,
)

SWITCH_LINE = (
    "To switch container apps, run the installer again and pick another — "
    "the data is restored fresh on the new one."
)
MOVE_LINE = "To move the install folder, see Moving the install folder in docs/updates.md."


@pytest.fixture(autouse=True)
def demo_clock(monkeypatch):
    """Relative times read the demo's fixed clock."""
    monkeypatch.setattr(common_module, "now", lambda: DEMO_NOW)


def make_app(bridge=None, flows=None):
    bridge = bridge if bridge is not None else FakeBridge()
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


def calls(bridge, name):
    return [c for c in bridge.calls if c[0] == name]


def notes(app):
    return list(app._notifications)


async def open_tab(pilot, app, key, kind, sources):
    """Open the tab on its digit and wait until every read has landed and it has drawn."""
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    await press_within(pilot, key)
    tab = app.screen.query_one(kind)
    await wait_until(pilot, lambda: set(sources) <= set(tab.data) and not tab._inflight)
    await wait_until(pilot, lambda: ready(tab))
    return tab


async def open_claude(pilot, app):
    return await open_tab(pilot, app, "4", ClaudeTab, ("status",))


async def open_containers(pilot, app):
    tab = await open_tab(pilot, app, "5", ContainersTab, ("findings", "settings", "metrics"))
    await wait_until(pilot, lambda: "logs" in tab.data and not tab._inflight)
    return tab


async def open_paths(pilot, app):
    return await open_tab(pilot, app, "6", PathsTab, ("settings", "metrics", "checks"))


def test_tabs_are_plugged_in():
    assert {"claude", "containers", "paths"} <= set(TAB_BUILDERS)


# ---- Claude -----------------------------------------------------------------------------


def test_claude_tab_words_and_mode_only_when_wired():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        code = texts(tab.query_one("#panel-code"))
        assert "registered" in code
        assert "~/embeddington/.venv/bin/python" in code and "exists" in code
        assert "stdio" in code  # Code is registered: there is a mode to name
        assert "settings file     ~/.claude.json" in code  # which Claude Code this is about
        assert "last seen by any Claude app 1 hour ago" in code  # a long label keeps its space
        # Where to look for it, and how to check without the app.
        assert "/mcp" in code and "embeddington-local" in code and "/plugin" in code
        assert "claude mcp get embeddington-local" in code
        assert "What does embeddington_status say?" in code  # one thing to try right away
        assert "last seen by any Claude app" in code and "1 hour ago" in code
        desktop = texts(tab.query_one("#panel-desktop"))
        assert "not wired" in desktop and "stdio" not in desktop
        assert "exists" not in desktop and "missing" not in desktop  # not Desktop's check

    run_app(app, scenario)

    other = FakeBridge()
    other.status_data["claude"].update(
        code="not registered", mcp_python_ok=None, desktop="wired, never connected"
    )
    app, _, _ = make_app(other)

    async def scenario2(pilot):
        tab = await open_claude(pilot, app)
        code = texts(tab.query_one("#panel-code"))
        assert "not registered" in code and "stdio" not in code and "not checked" in code
        assert "embeddington-setup --repair" in code and "/plugin" not in code
        assert "embeddington_status" not in code  # nothing to ask until it is there
        desktop = texts(tab.query_one("#panel-desktop"))
        assert "wired, never connected" in desktop and "stdio" in desktop

    run_app(app, scenario2)

    late = FakeBridge()
    late.status_data["claude"].update(code="unknown", code_connected=None, mcp_python_ok=None)
    late.status_data["unavailable"] = {"claude": late_card("claude", "mcp", "get")}
    app, _, _ = make_app(late)

    async def scenario_late(pilot):
        tab = await open_claude(pilot, app)
        code = texts(tab.query_one("#panel-code"))
        assert "unknown" in code and "EMB-52" in code and "within 30 seconds" in code
        # Not known isn't missing: nothing says to add it, or that it is broken.
        assert "--repair" not in code and "can't" not in code and "not registered" not in code
        assert "EMB-52" not in texts(tab.query_one("#panel-desktop"))
        assert tab.query_one("#connect-desktop").display  # Desktop is asked in another way

    run_app(app, scenario_late)

    for word, seen in ((True, "it can connect"), (False, "Press Test the tools to see why")):
        told = FakeBridge()
        told.status_data["claude"]["code_connected"] = word
        app, _, _ = make_app(told)

        async def scenario_told(pilot, seen=seen):
            tab = await open_claude(pilot, app)
            assert seen in texts(tab.query_one("#panel-code"))

        run_app(app, scenario_told)

    connected = FakeBridge()
    connected.status_data["claude"]["desktop"] = "connected 2026-12-12T07:30:00+00:00"
    app, _, _ = make_app(connected)

    async def scenario3(pilot):
        tab = await open_claude(pilot, app)
        assert "stdio" in texts(tab.query_one("#panel-desktop"))

    run_app(app, scenario3)

    absent = FakeBridge()
    absent.status_data["claude"].update(code="not installed", desktop="not installed")
    app, _, _ = make_app(absent)

    async def scenario4(pilot):
        tab = await open_claude(pilot, app)
        assert "stdio" not in texts(tab)

    run_app(app, scenario4)


def test_claude_interpreter_wired_elsewhere_or_gone_says_both_causes():
    """`mcp_python_ok` is False for a missing file and for a registration on another clone."""
    bridge = FakeBridge()
    bridge.status_data["claude"]["mcp_python_ok"] = False
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        code = texts(tab.query_one("#panel-code"))
        assert "not the one Claude uses, or missing" in code and "exists" not in code
        desktop = texts(tab.query_one("#panel-desktop"))
        assert "missing" not in desktop and "not the one Claude uses" not in desktop

    run_app(app, scenario)


def test_claude_tab_untrusted_path_and_unknown_interpreter_show_literally():
    bridge = FakeBridge()
    bridge.status_data["claude"].update(mcp_python="[bold]x[/]\n[link=y]z", mcp_python_ok=None)
    bridge.status_data["claude"]["last_connected"] = None
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        code = texts(tab.query_one("#panel-code"))
        assert "[bold]x[/]" in code and "[link=y]z" in code
        assert "not checked" in code and "never" in code

    run_app(app, scenario)


def test_claude_desktop_connected_says_when():
    bridge = FakeBridge()
    bridge.status_data["claude"]["desktop"] = "connected 2026-12-12T07:30:00+00:00"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        desktop = texts(tab.query_one("#panel-desktop"))
        assert "connected" in desktop and "2 hours ago" in desktop
        assert not tab.query_one("#connect-desktop", Button).display

    run_app(app, scenario)


@pytest.mark.parametrize(
    "server, noted", [("this install", False), ("unknown", True), (None, False)]
)
def test_claude_desktop_notes_a_connection_that_names_no_install(server, noted):
    bridge = FakeBridge()
    claude = bridge.status_data["claude"]
    claude["desktop"] = "connected 2026-12-12T07:30:00+00:00"
    if server is not None:  # an engine from before the field says nothing about it
        claude["desktop_server"] = server
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        panel = tab.query_one("#panel-desktop")
        assert "connected" in texts(panel) and "2 hours ago" in texts(panel)
        said = [str(w.render()) for w in panel.query(".note")]
        assert said == (["I can't tell to which embeddington."] if noted else [])

    run_app(app, scenario)


@pytest.mark.parametrize("state", ["not installed", "unsupported", "wired, never connected"])
def test_connect_desktop_button_only_when_present_and_not_wired(state):
    bridge = FakeBridge()
    bridge.status_data["claude"]["desktop"] = state
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        assert not tab.query_one("#connect-desktop", Button).display

    run_app(app, scenario)

    app, _, _ = make_app()  # the demo's Desktop is "not wired"

    async def scenario2(pilot):
        tab = await open_claude(pilot, app)
        assert tab.query_one("#connect-desktop", Button).display

    run_app(app, scenario2)


ON_WINDOWS = {"code": "not registered", "desktop": "not registered"}
SERVER_FOLDER = r"\\files\anna\Claude isn't on a drive of this PC, so I didn't look there"


def windows_tab(windows, look):
    """Open the tab of a WSL2 install with this Windows, and ``look(tab, code, desktop)``."""
    bridge = FakeBridge()
    bridge.status_data["claude"].update(desktop="unsupported", windows=windows)
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        look(tab, *(texts(tab.query_one(f"#panel-{name}")) for name in ("code", "desktop")))

    run_app(app, scenario)


def test_the_tab_offers_what_isnt_connected_on_windows():
    def look(tab, code, desktop):
        assert "not registered (optional)" in code and "not registered (optional)" in desktop
        assert "on Windows" in code and "settings file     ~/.claude.json" in code
        assert "Linux (WSL2) terminal: " in code and "embeddington-setup --repair" in code
        assert "isn't available" not in desktop and "unsupported" not in desktop
        assert tab.query_one("#connect-desktop", Button).display

    windows_tab(ON_WINDOWS, look)


def test_the_tab_says_when_desktop_on_windows_connected():
    def look(tab, code, desktop):
        assert "connected 2 hours ago, but I can't tell to which embeddington" in desktop
        assert "stdio" in desktop and "out of date: it runs Ubuntu, user me, /old" in code
        assert "embeddington update" in code
        assert not tab.query_one("#connect-desktop", Button).display

    at = "connected 2026-12-12T07:30:00+00:00"
    windows = {"code": "out of date", "code_says": "Ubuntu, user me, /old", "desktop": at}
    windows_tab({**windows, "desktop_server": "unknown"}, look)


@pytest.mark.parametrize(
    "windows, says, offers",
    [
        ({"desktop": "out of date", "desktop_says": "[b]x"}, "out of date: it runs [b]x", True),
        ({"desktop": "another install", "desktop_says": "Debian"}, "another install: Deb", True),
        ({"desktop": "unknown", "desktop_says": "Windows didn't answer"}, "didn't answer", False),
        ({"desktop": "unknown", "desktop_unseen": [SERVER_FOLDER]}, SERVER_FOLDER, True),
        ({"desktop": "registered"}, "registered, never connected", False),
        ({"desktop": "not installed"}, "isn't installed on Windows", False),
        ({"desktop": "can't be read", "desktop_says": "x isn't valid JSON"}, "valid JSON", False),
    ],
)
def test_the_desktop_panel_for_each_state_on_windows(windows, says, offers):
    def look(tab, code, desktop):
        assert says in desktop and "on Windows" not in code  # that one isn't installed
        assert tab.query_one("#connect-desktop", Button).display is offers

    windows_tab({"code": "not installed", **windows}, look)


def test_connect_desktop_names_the_folders_nobody_looked_at():
    left = [f"{SERVER_FOLDER}.", 'If Claude Desktop keeps its settings there, add this: "x": {}']
    runner = FakeFlowRunner([[result(0, {**proposed_doc("applied"), "left_out": left})]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        tab.query_one("#connect-desktop", Button).press()
        panel = tab.query_one("#run-panel")
        await wait_until(pilot, lambda: left[0] in texts(panel))
        assert left[1] in texts(panel) and "needs no change." not in texts(panel)
        await wait_until(pilot, lambda: not reads_in_flight(app) and not tab.flow_running)

    run_app(app, scenario)


CHECK_DOC = {
    "schema": 1,
    "healthy": True,
    "preflight": [{"name": "Python", "ok": True, "detail": "3.12"}],
    "rows": [
        {"name": "containers", "ok": True, "detail": "qdrant+arango running"},
        {"name": "mcp python", "ok": True, "detail": "Claude is wired to ~/e/.venv/bin/python"},
        {"name": "mcp tools", "ok": True, "detail": "server answered and lists every tool"},
    ],
}


def test_test_tools_runs_check_child():
    runner = FakeFlowRunner([[result(0, CHECK_DOC)]])
    app, bridge, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        await press_within(pilot, "tab")  # keyboard: the first button is Test the tools
        tab.query_one("#test-tools", Button).press()
        await wait_until(pilot, lambda: runner.runs)
        assert runner.runs == [["check", "--json"]]
        panel = tab.query_one("#run-panel")
        await wait_until(pilot, lambda: "mcp tools" in texts(panel))
        shown = texts(panel)
        assert "server answered and lists every tool" in shown and "OK" in shown
        assert "containers" not in shown  # only the Claude rows
        await wait_until(pilot, lambda: not reads_in_flight(app) and not tab.flow_running)

    run_app(app, scenario)


def test_test_tools_failing_row_says_failed_not_colour_alone():
    doc = {
        **CHECK_DOC,
        "healthy": False,
        "rows": [
            {"name": "mcp tools", "ok": False, "detail": "failed: timed out"},
        ],
    }
    runner = FakeFlowRunner([[result(1, doc)]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        tab.query_one("#test-tools", Button).press()
        panel = tab.query_one("#run-panel")
        await wait_until(pilot, lambda: "timed out" in texts(panel))
        assert "failed" in texts(panel)
        await wait_until(pilot, lambda: not reads_in_flight(app) and not tab.flow_running)

    run_app(app, scenario)


def test_test_tools_with_no_tools_row_says_so_and_a_broken_check_shows_a_card():
    runner = FakeFlowRunner(
        [[result(0, {"schema": 1, "healthy": True, "preflight": [], "rows": []})], [result(1, {})]]
    )
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        panel = tab.query_one("#run-panel")
        tab.query_one("#test-tools", Button).press()
        await wait_until(pilot, lambda: "didn't report" in texts(panel))
        await wait_until(pilot, lambda: not reads_in_flight(app) and not tab.flow_running)
        tab.query_one("#test-tools", Button).press()
        await wait_until(pilot, lambda: bool(panel.query(CardView)))
        await wait_until(pilot, lambda: not reads_in_flight(app) and not tab.flow_running)

    run_app(app, scenario)


def desktop_proposal(bridge):
    return bridge.add_proposal(
        "desktop-config-5d2e90", "desktop-config", "Connect Claude Desktop to embeddington"
    )


PROPOSE_ARGV = [
    "propose",
    "desktop-config",
    "--why",
    "Connect Claude Desktop to embeddington (asked for in the app).",
    "--json",
]
PID = "desktop-config-5d2e90"


def proposed_doc(status="pending"):
    return {
        "schema": 1,
        "kind": "propose",
        "proposal": {"id": PID, "kind": "desktop-config", "status": status},
    }


def test_connect_desktop_proposes_then_reviews_on_not_now_and_never_approves():
    runner = FakeFlowRunner([[block(), result(3, proposed_doc())]])
    app, bridge, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        tab.query_one("#connect-desktop", Button).press()
        await wait_until(pilot, lambda: runner.blocked)
        assert runner.runs == [PROPOSE_ARGV]  # on the one runner, the engine's own verb
        assert tab.flow_running and tab.query_one("#connect-desktop", Button).disabled
        desktop_proposal(bridge)  # the engine queued it
        runner.release()
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        assert app.screen.proposal_id == PID
        # the preview moves the focus to Not now when it arrives: wait for it (R18)
        await wait_until(pilot, lambda: not app.screen.query_one("#approve", Button).disabled)
        # Widget.focus() lands through call_later: wait for it, don't assert on the same turn
        await wait_until(pilot, lambda: getattr(app.focused, "id", None) == "not-now")
        assert not any(c[0] == "approve" for c in bridge.calls)  # the press never applied it
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        assert not any(c[0] == "approve" for c in bridge.calls)
        await wait_until(pilot, lambda: not reads_in_flight(app) and not tab.flow_running)

    run_app(app, scenario)


def test_connect_desktop_already_waiting_points_to_pending_and_does_not_propose():
    bridge = FakeBridge()
    runner = FakeFlowRunner()
    app, _, _ = make_app(bridge, runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        desktop_proposal(bridge)  # queued after the tab opened: only a fresh read sees it
        tab.query_one("#connect-desktop", Button).press()
        panel = tab.query_one("#run-panel")
        await wait_until(pilot, lambda: "Press p to open Pending" in texts(panel))
        assert runner.runs == []
        assert not isinstance(app.screen, ReviewModal)
        assert not tab.query_one("#connect-desktop", Button).disabled

    run_app(app, scenario)


def test_connect_desktop_failed_propose_shows_the_engines_card_not_a_generic_line():
    card = make_card("EMB-72", "Claude Desktop isn't on this machine.", "Nothing to do here.")
    runner = FakeFlowRunner([[result(1, {"schema": 1, "kind": "propose", "error": card})]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        tab.query_one("#connect-desktop", Button).press()
        panel = tab.query_one("#run-panel")
        await wait_until(pilot, lambda: "EMB-72" in texts(panel))
        shown = texts(panel)
        assert "Claude Desktop isn't on this machine." in shown
        assert "stopped before it finished" not in shown
        assert runner.runs == [PROPOSE_ARGV]
        await wait_until(pilot, lambda: not reads_in_flight(app) and not tab.flow_running)

    run_app(app, scenario)


def test_connect_desktop_already_done_says_no_change_and_opens_nothing():
    runner = FakeFlowRunner([[result(0, proposed_doc("applied"))]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        tab.query_one("#connect-desktop", Button).press()
        await wait_until(pilot, lambda: "needs no change" in texts(tab.query_one("#run-panel")))
        assert not isinstance(app.screen, ReviewModal)
        await wait_until(pilot, lambda: not reads_in_flight(app) and not tab.flow_running)

    run_app(app, scenario)


def test_connect_desktop_pending_read_failure_shows_a_card_and_proposes_nothing():
    bridge = FakeBridge()
    bridge.queue("pending", None, None, "EMB-31")  # the tab's reads first, then the press
    runner = FakeFlowRunner()
    app, _, _ = make_app(bridge, runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        before = len(calls(bridge, "pending"))
        bridge.fail["pending"] = "EMB-31"
        tab.query_one("#connect-desktop", Button).press()
        await wait_until(pilot, lambda: "EMB-31" in texts(tab.query_one("#run-panel")))
        assert runner.runs == [] and len(calls(bridge, "pending")) > before

    run_app(app, scenario)


def test_q_during_connect_desktop_asks_and_stops_the_run():
    runner = FakeFlowRunner([[block(), result(3, proposed_doc())]])
    app, bridge, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        tab.query_one("#connect-desktop", Button).press()
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "q")
        await wait_until(pilot, lambda: on_top(app, StopRunConfirm))
        app.screen.query_one("#yes", Button).press()
        await wait_until(pilot, lambda: not runner.running)
        assert runner.stops == 1
        await wait_until(pilot, lambda: "stopped" in texts(tab.query_one("#run-panel")))
        assert not isinstance(app.screen, ReviewModal)
        await wait_until(pilot, lambda: not reads_in_flight(app) and not tab.flow_running)

    run_app(app, scenario)


def test_one_run_at_a_time_across_tabs_for_the_claude_buttons():
    runner = FakeFlowRunner([[block(), result(0, CHECK_DOC)]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_claude(pilot, app)
        await press_within(pilot, "1", "c")  # a health check on Home
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "4")
        tab.query_one("#test-tools", Button).press()
        tab.query_one("#connect-desktop", Button).press()
        await wait_until(
            pilot, lambda: any("Another update, check or repair" in n.message for n in notes(app))
        )
        assert len(runner.runs) == 1
        runner.release()
        await wait_until(pilot, lambda: not runner.running)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_the_propose_verb_is_the_engines_and_takes_a_why():
    """The argv the tab runs parses under the real `embeddington` parser."""
    from installer import command

    args = command._build_parser().parse_args(PROPOSE_ARGV)
    assert (args.kind, args.params, args.json) == ("desktop-config", [], True)
    assert args.why.startswith("Connect Claude Desktop")


def test_a_late_status_after_leaving_claude_changes_nothing():
    import threading

    class Slow(FakeBridge):
        def __init__(self):
            super().__init__()
            self.gate = threading.Event()
            self.started = threading.Event()

        def status(self):
            self.started.set()
            self.gate.wait(5)
            return super().status()

    bridge = Slow()
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: bridge.started.is_set())
        tab = app.screen.query_one(ClaudeTab)
        await tab.remove()
        bridge.gate.set()
        await wait_until(pilot, lambda: not [w for w in app.workers if not w.is_finished])
        assert not [w for w in app.workers if w.state.name == "ERROR"]

    run_app(app, scenario)


# ---- Containers -------------------------------------------------------------------------


def test_containers_shows_runtimes_active_services_and_the_switch_line():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        runtimes = texts(tab.query_one("#panel-runtimes"))
        for word in ("OK", "NOT RUNNING", "NOT SUPPORTED"):
            assert word in runtimes
        assert "OrbStack" in runtimes and "Docker Desktop" in runtimes
        assert "server 27.3.1" in runtimes  # evidence
        # Only OrbStack is needed, so the ones that are off aren't shown as trouble.
        words = tab.query_one("#panel-runtimes").query(StateWord)
        assert words and not [w for w in words if w.has_class("bad")]
        assert "orbstack" in runtimes  # the active one, from settings
        assert "detected" in runtimes and "answered in 41 ms" in runtimes
        services = texts(tab.query_one("#panel-services"))
        for name in ("qdrant", "arango", "embed"):
            assert name in services
        assert "running" in services and "cpu 3.2%" in services
        assert "1.7G/2G HIGH" in services and "memory 640M, no limit" in services
        assert SWITCH_LINE in texts(tab)

    run_app(app, scenario)


def test_containers_logs_switch_service():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        assert calls(bridge, "logs") == [("logs", ("qdrant", 100))]
        log = tab.query_one("#service-log", Log)
        assert "collection ready" in "\n".join(log.lines)
        select = tab.query_one("#log-service", Select)
        assert [v for _label, v in select._options if v is not Select.BLANK] == [
            "qdrant",
            "arango",
            "embed",
        ]
        select.value = "arango"
        await wait_until(pilot, lambda: ("logs", ("arango", 100)) in bridge.calls)
        await wait_until(pilot, lambda: "ready for business" in "\n".join(log.lines))
        assert "collection ready" not in "\n".join(log.lines)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_containers_log_lines_are_shown_literally():
    bridge = FakeBridge()
    bridge.logs_data["qdrant"] = "== qdrant ==\n[bold]x[/] [link=y]z\x1b[31m red"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        shown = "\n".join(tab.query_one("#service-log", Log).lines)
        assert "[bold]x[/] [link=y]z" in shown and "\x1b" not in shown

    run_app(app, scenario)


def test_containers_unreadable_logs_say_so():
    bridge = FakeBridge()
    bridge.logs = lambda service, lines: (
        bridge.calls.append(("logs", (service, lines))) or ("== qdrant ==\nnot answering", False)
    )
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        assert "couldn't be read" in texts(tab)

    run_app(app, scenario)


def test_containers_shows_each_limit_and_the_whole_memory_once():
    app, _, _ = make_app()

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        services = texts(tab.query_one("#panel-services"))
        assert "1.7G/2G HIGH" in services and "memory 912M, no limit" in services
        assert services.count("16G, shared by every container") == 1

    run_app(app, scenario)


def test_containers_odd_service_rows_do_not_crash():
    bridge = FakeBridge()
    bridge.metrics_data["services"] = [
        {"name": "[bold]q", "state": "running", "mem_used_bytes": "x", "cpu_percent": True},
        "junk",
        {"name": "embed", "state": "down", "mem_used_bytes": None, "mem_limit_bytes": None},
    ]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        services = texts(tab.query_one("#panel-services"))
        assert "[bold]q" in services and "down" in services and "cpu —" in services

    run_app(app, scenario)


# ---- who can connect --------------------------------------------------------------------

NETWORK_KEY = "stack.network_access"


@pytest.mark.parametrize(
    ("value", "word", "said"),
    [
        ("off", "off", "Only this computer can connect"),
        ("on", "on", "ask for their key and password"),
    ],
)
def test_containers_says_who_can_connect(value, word, said):
    app, _, _ = make_app(FakeBridge(setting_values={NETWORK_KEY: value}))

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        assert tab.query_one("#network", Switch).value is (value == "on")
        shown = texts(tab.query_one("#panel-network"))
        assert "Let other computers connect" in shown and said in shown
        assert str(tab.query_one("#network-word", Static).render()) == word

    run_app(app, scenario)


def test_letting_others_connect_opens_the_review_on_not_now():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        switch = tab.query_one("#network", Switch)
        assert not calls(bridge, "set_setting")  # drawing it asked for nothing
        await focus_and_press(pilot, switch, "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        assert calls(bridge, "set_setting") == [("set_setting", (NETWORK_KEY, "on"))]
        assert app.screen.proposal_id == bridge.proposals[-1].id
        await wait_until(pilot, lambda: app.screen.query_one("#not-now", Button).has_focus)
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: not tab._inflight and not switch.disabled)
        assert switch.value is False  # back to what the engine says
        assert len(calls(bridge, "set_setting")) == 1

    run_app(app, scenario)


def test_a_switch_the_engine_refuses_shows_its_card_and_goes_back():
    bridge = FakeBridge()
    bridge.queue("set_setting", "EMB-82")
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        switch = tab.query_one("#network", Switch)
        await focus_and_press(pilot, switch, "enter")
        await wait_until(pilot, lambda: tab.query("#network-card CardView"))
        assert "EMB-82" in texts(tab.query_one("#network-card"))
        await wait_until(pilot, lambda: not tab._inflight and not switch.disabled)
        assert switch.value is False
        assert tab.query("#network-card CardView")  # the read after it keeps the card

    run_app(app, scenario)


def test_the_switch_is_off_limits_while_the_settings_cannot_be_read():
    bridge = FakeBridge(fail={"settings": "EMB-72"})
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        assert tab.query_one("#network", Switch).disabled
        assert "Not available." in texts(tab.query_one("#panel-network"))

    run_app(app, scenario)


def test_an_error_card_on_the_switch_goes_once_the_settings_can_be_read_again():
    bridge = FakeBridge(fail={"settings": "EMB-72"})
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        assert "EMB-72" in texts(tab.query_one("#network-card"))
        del bridge.fail["settings"]
        await press_within(pilot, "r")
        await wait_until(pilot, lambda: not tab.query_one("#network", Switch).disabled)
        assert not tab.query("#network-card CardView")
        # A refused change's card is news about that change: reading again keeps it.
        bridge.queue("set_setting", "EMB-82")
        await focus_and_press(pilot, tab.query_one("#network", Switch), "enter")
        await wait_until(pilot, lambda: "EMB-82" in texts(tab.query_one("#network-card")))
        await wait_until(pilot, lambda: not tab.query_one("#network", Switch).disabled)
        await press_within(pilot, "r")
        await wait_until(pilot, lambda: not tab._inflight)
        assert "EMB-82" in texts(tab.query_one("#network-card"))

    run_app(app, scenario)


def test_containers_refresh_never_piles_up_reads():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        tab = await open_containers(pilot, app)
        before = len(calls(bridge, "metrics"))
        for _ in range(4):
            tab.refresh_data()
        await wait_until(pilot, lambda: not tab._inflight)
        assert len(calls(bridge, "metrics")) - before <= 2

    run_app(app, scenario)


# ---- Paths ------------------------------------------------------------------------------


def test_paths_state_folder_read_only_with_origin():
    bridge = FakeBridge()
    bridge.setting_values["state.dir"] = "/data/embeddington"
    bridge.setting_evidence["state.dir"] = "set by XDG_DATA_HOME"
    app, bridge, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_paths(pilot, app)
        state = tab.query_one("#panel-state")
        shown = texts(state)
        assert "/data/embeddington" in shown and "set by XDG_DATA_HOME" in shown
        assert "read-only" in shown.lower()
        assert not state.query(Input) and not state.query(Button)
        install = texts(tab.query_one("#panel-install"))
        assert "~/embeddington" in install
        assert "OK" in install and "You can write here." in install
        assert ("check_dir", ("~/embeddington",)) in bridge.calls
        volumes = texts(tab.query_one("#panel-volumes"))
        assert "embeddington_qdrant_data" in volumes and "embeddington_arango_data" in volumes
        assert MOVE_LINE in texts(tab)
        assert [b.id for b in tab.query(Button)] == ["uninstall"]  # and none that moves it

    run_app(app, scenario)


@pytest.mark.parametrize(
    ("origin", "word"),
    [
        ("set by EMBEDDINGTON_HOME", "EMBEDDINGTON_HOME"),
        ("the default location", "default"),
    ],
)
def test_paths_state_folder_says_how_it_was_found(origin, word):
    bridge = FakeBridge()
    bridge.setting_evidence["state.dir"] = origin
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_paths(pilot, app)
        assert origin in texts(tab.query_one("#panel-state"))

    run_app(app, scenario)


def test_paths_install_checks_show_their_words():
    from installer.tui.bridge import PathCheck

    bridge = FakeBridge()
    bridge.dir_checks["~/embeddington"] = [
        PathCheck("writable", "refuse", "You can't write here."),
        PathCheck("disk", "warn", "12 GB free, tight."),
    ]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_paths(pilot, app)
        install = texts(tab.query_one("#panel-install"))
        assert "REFUSE" in install and "You can't write here." in install
        assert "WARN" in install and "12 GB free, tight." in install

    run_app(app, scenario)


def test_paths_untrusted_text_shows_literally():
    bridge = FakeBridge()
    bridge.setting_values["install.path"] = "[bold]~/e[/]"
    bridge.setting_values["state.dir"] = "[link=x]/d[/]"
    bridge.metrics_data["volumes"] = [{"name": "[red]v[/]", "bytes": 1}, "junk"]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_paths(pilot, app)
        shown = texts(tab)
        assert "[bold]~/e[/]" in shown and "[link=x]/d[/]" in shown and "[red]v[/]" in shown

    run_app(app, scenario)


def test_paths_install_folder_change_reads_the_checks_again():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        tab = await open_paths(pilot, app)
        bridge.setting_values["install.path"] = "~/elsewhere"
        tab.refresh_data()
        await wait_until(pilot, lambda: ("check_dir", ("~/elsewhere",)) in bridge.calls)
        await wait_until(pilot, lambda: not tab._inflight)

    run_app(app, scenario)


# ---- every tab: a failing read shows a card ----------------------------------------------

FAILURES = [
    ("4", ClaudeTab, "status", ("status",)),
    ("5", ContainersTab, "findings", ("findings",)),
    ("5", ContainersTab, "settings", ("settings",)),
    ("5", ContainersTab, "metrics", ("metrics",)),
    ("5", ContainersTab, "logs", ("findings",)),
    ("6", PathsTab, "settings", ("settings",)),
    ("6", PathsTab, "metrics", ("metrics",)),
    ("6", PathsTab, "check_dir", ("settings", "metrics")),
]


@pytest.mark.parametrize("failing", ["EMB-31", "EMB-33", "RuntimeError"])
@pytest.mark.parametrize(("key", "kind", "method", "sources"), FAILURES)
def test_tabs_show_card_when_read_fails(key, kind, method, sources, failing):
    if failing == "RuntimeError":
        fail = make_card("EMB-99", "Something unexpected went wrong (RuntimeError).", "Report it.")
        code = "EMB-99"
    else:
        fail = failing
        code = failing
    bridge = FakeBridge(fail={method: fail})
    app, bridge, _ = make_app(bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await press_within(pilot, key)
        tab = app.screen.query_one(kind)
        await wait_until(pilot, lambda: ready(tab) and not tab._inflight)
        await wait_until(pilot, lambda: mounted(tab, "CardView") and code in texts(tab))
        assert "Traceback" not in texts(tab)
        # the other tabs keep working
        await press_within(pilot, "1")
        assert app.screen.query_one("#tabs").active == "tab-home"
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)


def test_a_plain_exception_in_a_bridge_read_is_an_emb99_card():
    class Broken(FakeBridge):
        def metrics(self):
            raise RuntimeError("boom CANARY")

    app, _, _ = make_app(Broken())

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await press_within(pilot, "6")
        tab = app.screen.query_one(PathsTab)
        await wait_until(pilot, lambda: ready(tab) and bool(tab.query(CardView)))
        assert "EMB-99" in texts(tab) and "RuntimeError" in texts(tab)
        assert "CANARY" not in texts(tab)
        await wait_until(pilot, lambda: not reads_in_flight(app))

    run_app(app, scenario)
