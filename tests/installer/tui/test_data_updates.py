"""The Data and Updates tabs: charts and volumes, the schedule, the history table, update now."""

import pytest
from textual.widgets import Button, DataTable, Input, Static, Switch

from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import UPDATE_STEPS, Route, SetOutcome, make_card
from installer.tui.control import TAB_BUILDERS, ControlCenter
from installer.tui.control import common as common_module
from installer.tui.control.common import StopRunConfirm
from installer.tui.control.data import DataTab
from installer.tui.control.updates import UpdatesTab, run_code
from installer.tui.demo import DEMO_NOW, FakeBridge, FakeFlowRunner, block, line, result, step
from installer.tui.review import ReviewModal
from installer.tui.widgets import BarChart, CardView
from tests.installer.tui.conftest import (
    focus_and_press,
    late_card,
    on_top,
    press_within,
    reads_in_flight,
    ready,
    run_app,
    wait_until,
)

TIME_MESSAGE = "Use a time like 06:00 (24-hour)."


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


async def open_data(pilot, app):
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    await press_within(pilot, "2")
    tab = app.screen.query_one(DataTab)
    await wait_until(pilot, lambda: "metrics" in tab.data and not tab._inflight)
    await wait_until(pilot, lambda: ready(tab))
    return tab


async def open_updates(pilot, app):
    await wait_until(pilot, lambda: on_top(app, ControlCenter))
    await press_within(pilot, "3")
    tab = app.screen.query_one(UpdatesTab)
    await wait_until(
        pilot, lambda: {"status", "history", "settings"} <= set(tab.data) and not tab._inflight
    )
    await wait_until(pilot, lambda: ready(tab))
    return tab


def calls(bridge, name):
    return [c for c in bridge.calls if c[0] == name]


def test_tabs_are_plugged_in():
    assert "data" in TAB_BUILDERS and "updates" in TAB_BUILDERS


# ---- Data -------------------------------------------------------------------------------


def test_data_renders_each_release_with_charts():
    app, _, _ = make_app()

    async def scenario(pilot):
        tab = await open_data(pilot, app)
        sections = list(tab.query(".release"))
        assert len(sections) == 3
        for section, name in zip(sections, ("australia", "yokohama", "zurich"), strict=True):
            shown = texts(section)
            assert name in shown
            assert "Entity types" in shown and "Relationships" in shown
            assert len(section.query(BarChart)) == 2
        first = texts(sections[0])
        assert "412,880" in first and "96,214" in first and "301,877" in first
        assert "Table" in first and "HAS_FIELD" in first
        everything = texts(tab)
        assert "embeddington_qdrant_data · 3.1 GB" in everything
        assert "embeddington_arango_data · 1.9 GB" in everything
        assert "Disk free " in everything and " GB" in everything.split("Disk free ")[1]

    run_app(app, scenario)


def test_data_unknown_volume_size_is_a_dash():
    bridge = FakeBridge()
    bridge.metrics_data["volumes"][0]["bytes"] = None
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_data(pilot, app)
        assert "embeddington_qdrant_data · —" in texts(tab)

    run_app(app, scenario)


def test_data_unavailable_graph_shows_card():
    bridge = FakeBridge()
    bridge.metrics_data["graph"] = None
    bridge.metrics_data["unavailable"] = {
        "graph": make_card(
            "EMB-33", "The graph store refused the password.", "Set it in consumer/.env."
        )
    }
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_data(pilot, app)
        assert len(tab.query(CardView)) == 1
        shown = texts(tab)
        assert "EMB-33" in shown and "refused the password" in shown
        assert not tab.query(".release")
        assert "embeddington_qdrant_data" in shown  # volumes still draw

    run_app(app, scenario)


def test_data_failing_read_shows_card_and_other_tabs_work():
    bridge = FakeBridge()
    bridge.fail["metrics"] = "EMB-21"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_data(pilot, app)
        assert "EMB-21" in texts(tab)
        await press_within(pilot, "3")
        assert "fresh" in texts(app.screen.query_one(UpdatesTab))

    run_app(app, scenario)


def test_data_plain_exception_is_emb99_card():
    class Broken(FakeBridge):
        def metrics(self):
            raise RuntimeError("CANARY boom")

    app, _, _ = make_app(Broken())

    async def scenario(pilot):
        tab = await open_data(pilot, app)
        shown = texts(tab)
        assert "EMB-99" in shown and "RuntimeError" in shown and "CANARY" not in shown

    run_app(app, scenario)


def test_data_untrusted_names_show_literally_and_odd_rows_do_not_crash():
    bridge = FakeBridge()
    bridge.metrics_data["graph"][0]["release"] = "[/]boom[bold]"
    bridge.metrics_data["graph"][0]["types"] = [["[red]Table[/]", 5], "junk", ["x", "NaN"]]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_data(pilot, app)
        shown = texts(tab)
        assert "[/]boom[bold]" in shown and "[red]Table[/]" in shown

    run_app(app, scenario)


def test_data_refresh_never_piles_up_reads():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        tab = await open_data(pilot, app)
        before = len(calls(bridge, "metrics"))
        for _ in range(5):
            tab.refresh_data()
        await wait_until(pilot, lambda: not tab._inflight)
        assert len(calls(bridge, "metrics")) <= before + 2

    run_app(app, scenario)


# ---- Updates: last run and schedule -----------------------------------------------------


def test_updates_shows_last_run_and_staleness():
    bridge = FakeBridge()
    bridge.status_data["updates"]["tier"] = "stale"
    bridge.status_data["updates"]["days"] = 4
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        last = texts(tab.query_one("#panel-last"))
        assert "ok" in last and "1m 35s" in last and "an unattended run" in last
        assert "stale" in last and "4 days" in last

    run_app(app, scenario)


def test_updates_shows_the_card_of_what_did_not_answer_in_time():
    bridge = FakeBridge()
    bridge.status_data["updates"]["schedule"] = "unknown"
    bridge.status_data["unavailable"] = {"updates": late_card("crontab", "-l")}
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        last = texts(tab.query_one("#panel-last"))
        assert "EMB-62" in last and "within 30 seconds" in last
        assert "1m 35s" in last and "fresh" in last  # what is known stays

    run_app(app, scenario)


def test_updates_last_run_failed_and_paused_say_so():
    bridge = FakeBridge()
    bridge.history_data[0]["ok"] = False
    bridge.history_data[0]["code"] = "EMB-41"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        last = texts(tab.query_one("#panel-last"))
        assert "failed" in last and "EMB-41" in last

    run_app(app, scenario)

    bridge = FakeBridge()
    bridge.history_data[0]["waiting"] = True
    app, _, _ = make_app(bridge)

    async def scenario2(pilot):
        tab = await open_updates(pilot, app)
        assert "paused for you" in texts(tab.query_one("#panel-last"))

    run_app(app, scenario2)


def test_updates_schedule_shows_values_and_sources():
    bridge = FakeBridge(setting_values={"updates.enabled": "on", "updates.time": "07:15"})
    bridge.setting_sources["updates.enabled"] = "detected"
    bridge.setting_sources["updates.time"] = "you"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        assert tab.query_one("#enabled", Switch).value is True
        assert tab.query_one("#time", Input).value == "07:15"
        shown = texts(tab.query_one("#panel-schedule"))
        assert "Nightly updates" in shown and "detected" in shown
        assert "Update time" in shown and "you" in shown

    run_app(app, scenario)


def test_updates_shows_no_time_while_nightly_updates_are_off():
    """A time would say that something runs then. The field comes back with the switch."""
    bridge = FakeBridge(setting_values={"updates.enabled": "on", "updates.time": "07:15"})
    app, bridge, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        row, field = tab.query_one("#time-row"), tab.query_one("#time", Input)
        assert row.display and field.value == "07:15"
        field.value = ""
        await focus_and_press(pilot, field, "2", "5", "colon", "9", "9", "enter")
        await wait_until(pilot, lambda: TIME_MESSAGE in texts(tab.query_one("#panel-schedule")))
        bridge.setting_values["updates.enabled"] = "off"
        tab.refresh_data()
        await wait_until(pilot, lambda: not row.display)
        shown = texts(tab.query_one("#panel-schedule"))
        assert TIME_MESSAGE not in shown  # nor what was wrong with the time typed before
        await wait_until(pilot, lambda: not field.has_focus)  # a moment after it is hidden
        assert tab.query_one("#enabled", Switch).display
        await wait_until(pilot, lambda: not tab._inflight)
        bridge.setting_values["updates.enabled"] = "on"
        tab.refresh_data()
        await wait_until(pilot, lambda: row.display)
        assert field.value == "07:15" and not field.disabled

    run_app(app, scenario)


def test_updates_doesnt_call_a_schedule_off_that_couldnt_be_read():
    """A switch that shows "off" would offer to turn on what may well be on."""
    app, bridge, _ = make_app(FakeBridge(setting_values={"updates.enabled": "on"}))
    late = "Your crontab couldn't be read within 30 seconds."

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        for key in ("updates.enabled", "updates.time"):
            bridge.setting_values[key] = bridge.setting_sources[key] = "unknown"
            bridge.setting_evidence[key] = late
        tab.refresh_data()
        await wait_until(pilot, lambda: late in texts(tab.query_one("#panel-schedule")))
        shown = texts(tab.query_one("#panel-schedule"))
        assert "unknown" in shown and "off" not in shown.split()
        assert tab.query_one("#enabled", Switch).disabled
        assert not tab.query_one("#time-row").display
        await wait_until(pilot, lambda: not tab._inflight)
        for key, value in (("updates.enabled", "on"), ("updates.time", "07:15")):
            bridge.setting_values[key], bridge.setting_sources[key] = value, "detected"
            bridge.setting_evidence.pop(key)
        tab.refresh_data()
        await wait_until(pilot, lambda: tab.query_one("#time-row").display)
        assert not tab.query_one("#enabled", Switch).disabled
        assert late not in texts(tab.query_one("#panel-schedule"))
        assert not [c for c in bridge.calls if c[0] == "set_setting"]

    run_app(app, scenario)


def test_updates_time_change_just_do_it_calls_set_setting():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        field = tab.query_one("#time", Input)
        field.value = ""
        await focus_and_press(pilot, field, "0", "7", "colon", "3", "0", "enter")
        await wait_until(pilot, lambda: calls(bridge, "set_setting"))
        assert calls(bridge, "set_setting") == [("set_setting", ("updates.time", "07:30"))]
        assert not isinstance(app.screen, ReviewModal)
        await wait_until(pilot, lambda: "you" in texts(tab.query_one("#panel-schedule")))
        assert field.value == "07:30"

    run_app(app, scenario)


def test_updates_bad_time_says_so_and_calls_nothing():
    app, bridge, _ = make_app()

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        field = tab.query_one("#time", Input)
        field.value = ""
        await focus_and_press(pilot, field, "2", "5", "colon", "9", "9", "enter")
        await wait_until(pilot, lambda: TIME_MESSAGE in texts(tab.query_one("#panel-schedule")))
        assert TIME_MESSAGE in texts(tab.query_one("#panel-schedule"))
        assert not calls(bridge, "set_setting")

    run_app(app, scenario)


def test_updates_enable_queues_and_opens_review():
    bridge = FakeBridge(setting_values={"updates.enabled": "off"})
    app, bridge, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        switch = tab.query_one("#enabled", Switch)
        assert switch.value is False
        await focus_and_press(pilot, switch, "enter")
        await wait_until(pilot, lambda: on_top(app, ReviewModal))
        modal = app.screen
        await wait_until(pilot, lambda: not modal.query_one("#approve", Button).disabled)
        assert calls(bridge, "set_setting") == [("set_setting", ("updates.enabled", "on"))]
        pid = calls(bridge, "set_setting") and bridge.proposals[-1].id
        assert app.screen.proposal_id == pid
        assert app.screen.query_one("#not-now", Button).has_focus
        # opens on Not now (R10): leaving changes nothing and the switch goes back
        await press_within(pilot, "escape")
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, lambda: not tab._inflight)
        assert switch.value is False
        assert len(calls(bridge, "set_setting")) == 1  # the read-back did not set anything

    run_app(app, scenario)


def test_updates_set_setting_failure_shows_a_card_and_keeps_value():
    bridge = FakeBridge()
    bridge.queue("set_setting", "EMB-72")
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        field = tab.query_one("#time", Input)
        field.value = "07:30"
        await focus_and_press(pilot, field, "enter")
        await wait_until(pilot, lambda: "EMB-72" in texts(tab))
        assert len(tab.query("#panel-schedule CardView")) == 1

    run_app(app, scenario)


def test_updates_settings_read_failure_shows_card_and_disables_controls():
    bridge = FakeBridge()
    bridge.fail["settings"] = "EMB-71"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        assert "EMB-71" in texts(tab.query_one("#panel-schedule"))
        assert tab.query_one("#enabled", Switch).disabled
        assert tab.query_one("#time", Input).disabled
        assert "fresh" in texts(tab.query_one("#panel-last"))

    run_app(app, scenario)


# ---- Updates: the history table ---------------------------------------------------------


def test_updates_history_table_rows():
    bridge = FakeBridge()
    extra = [
        dict(bridge.history_data[1], at=f"2026-11-{d:02d}T06:00:00+00:00") for d in range(1, 29)
    ]
    bridge.history_data = bridge.history_data + extra  # 40 runs
    bridge.history_data[1]["code"] = "[red]EMB-41[/]"
    bridge.history_data[1]["ok"] = False
    bridge.history_data[2].update(ok=False, code=None, stopped=True)
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        table = tab.query_one(DataTable)
        assert table.row_count == 30
        assert calls(bridge, "history")[0][1] == (30,)
        heads = [str(c.label) for c in table.columns.values()]
        assert heads == ["When", "Flow", "Result", "Code", "Duration", "Actor"]
        first = [str(c) for c in table.get_row_at(0)]
        assert first[0] == "2026-12-12 06:00" and first[1] == "update"
        assert first[2] == "■ ok" and first[4] == "1m 35s" and first[5] == "an unattended run"
        second = [str(c) for c in table.get_row_at(1)]
        assert second[2] == "✕ failed" and second[3] == "[red]EMB-41[/]"
        stopped = [str(c) for c in table.get_row_at(2)]
        assert stopped[2] == "□ stopped" and stopped[3] == ""
        paused = [str(c) for c in table.get_row_at(7)]
        assert paused[2] == "◆ paused for you"

    run_app(app, scenario)


def test_updates_history_failing_read_shows_card_not_a_table():
    bridge = FakeBridge()
    bridge.fail["history"] = "EMB-21"
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        assert "EMB-21" in texts(tab.query_one("#panel-history"))
        assert "Not available" in texts(tab.query_one("#panel-last")) or "EMB-21" in texts(tab)
        assert "Update now" in texts(tab)

    run_app(app, scenario)


def test_updates_empty_history_says_so():
    bridge = FakeBridge()
    bridge.history_data = []
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        assert "No runs yet." in texts(tab)

    run_app(app, scenario)


# ---- Updates: update now ----------------------------------------------------------------


def scripted_update(pause=True):
    events = []
    for name in UPDATE_STEPS:
        events += [step(name, "start"), line(f"{name}: working")]
        if name == "stack" and pause:
            events += [block()]
        events += [step(name, "done")]
    doc = {"schema": 1, "kind": "update-result", "ok": True, "exit_code": 0, "receipt": ["Done."]}
    return events + [result(0, doc)]


def test_update_now_button_runs_the_update_with_its_steps():
    runner = FakeFlowRunner([scripted_update()])
    app, bridge, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        assert runner.runs == [["update", "--yes", "--json"]]
        lane = texts(tab.query_one("#run-panel"))
        assert "╳ code" in lane and "● stack" in lane and "· graph" in lane
        assert tab.flow_running
        assert tab.query_one("#update", Button).disabled
        await press_within(pilot, "u")  # one run at a time
        assert len(runner.runs) == 1
        statuses = len(calls(bridge, "status"))
        runner.release()
        await wait_until(pilot, lambda: not runner.running)
        await wait_until(pilot, lambda: len(calls(bridge, "status")) > statuses)
        assert "The update finished." in texts(tab.query_one("#run-panel"))
        assert not tab.query_one("#update", Button).disabled

    run_app(app, scenario)


def test_update_now_click_on_the_button():
    runner = FakeFlowRunner([scripted_update(pause=False)])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        tab.query_one("#update", Button).press()
        await wait_until(pilot, lambda: runner.runs)
        await wait_until(pilot, lambda: not tab.flow_running)

    run_app(app, scenario)


def test_a_failed_update_shows_its_card():
    doc = {
        "schema": 1,
        "kind": "update-result",
        "ok": False,
        "errors": [make_card("EMB-41", "The download stopped.", "Check the network.")],
    }
    runner = FakeFlowRunner([[step("stack", "failed"), result(1, doc)]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: "EMB-41" in texts(tab.query_one("#run-panel")))

    run_app(app, scenario)


def test_q_during_an_update_asks_and_yes_stops_it():
    runner = FakeFlowRunner([scripted_update()])
    app, bridge, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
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
        await wait_until(pilot, lambda: "stopped" in texts(tab.query_one("#run-panel")))
        # The run's end makes every tab read again; let those reads land before the app
        # closes (a read landing mid-teardown trips a NoMatches in UpdatesTab._replace).
        await wait_until(pilot, lambda: len(bridge.calls) > before and not reads_in_flight(app))

    run_app(app, scenario)


def test_home_cannot_start_a_second_run_while_updates_runs():
    runner = FakeFlowRunner([scripted_update()])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        await open_updates(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "1", "u")
        assert len(runner.runs) == 1
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_a_late_read_after_updates_is_gone_does_nothing():
    import threading

    class Slow(FakeBridge):
        def __init__(self):
            super().__init__()
            self.gate = threading.Event()
            self.started = threading.Event()

        def history(self, limit=30):
            self.started.set()
            self.gate.wait(5)
            return super().history(limit)

    bridge = Slow()
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await press_within(pilot, "3")
        await wait_until(pilot, bridge.started.is_set)
        await app.screen.query_one(UpdatesTab).remove()
        bridge.gate.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.is_running

    run_app(app, scenario)


def test_a_late_set_setting_result_after_leaving_does_nothing():
    import threading

    class Slow(FakeBridge):
        def __init__(self):
            super().__init__(setting_values={"updates.enabled": "off"})
            self.gate = threading.Event()
            self.started = threading.Event()

        def set_setting(self, key, raw):
            self.started.set()
            self.gate.wait(5)
            return super().set_setting(key, raw)

    bridge = Slow()
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await focus_and_press(pilot, tab.query_one("#enabled", Switch), "enter")
        await wait_until(pilot, bridge.started.is_set)
        await tab.remove()
        bridge.gate.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.is_running and not isinstance(app.screen, ReviewModal)

    run_app(app, scenario)


def test_data_chart_rows_are_capped_at_twelve():
    bridge = FakeBridge()
    bridge.metrics_data["graph"][0]["types"] = [[f"T{i}", 100 - i] for i in range(50)]
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_data(pilot, app)
        first = tab.query(".release").first()
        chart = first.query(BarChart).first()
        assert len(chart.lines) == 12 and "T0" in chart.lines[0]

    run_app(app, scenario)


def test_a_queued_change_without_an_id_says_waiting_not_saved():
    class NoId(FakeBridge):
        def set_setting(self, key, raw):
            self.calls.append(("set_setting", (key, raw)))
            return SetOutcome(key, raw, Route.QUEUE, None)

    app, bridge, _ = make_app(NoId(setting_values={"updates.enabled": "off"}))

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await focus_and_press(pilot, tab.query_one("#enabled", Switch), "enter")
        await wait_until(pilot, lambda: calls(bridge, "set_setting"))
        await wait_until(pilot, lambda: any("waiting in Pending" in n.message for n in notes(app)))
        assert not any(n.message == "Saved." for n in notes(app))
        assert not isinstance(app.screen, ReviewModal)

    run_app(app, scenario)


def test_a_saved_change_is_shown_with_its_note():
    class Noted(FakeBridge):
        def set_setting(self, key, raw):
            self.calls.append(("set_setting", (key, raw)))
            return SetOutcome(key, raw, Route.APPLY, None, "Look with crontab -e.")

    app, _, _ = make_app(Noted(setting_values={"updates.enabled": "off"}))

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await focus_and_press(pilot, tab.query_one("#enabled", Switch), "enter")
        said = "Saved. Look with crontab -e."
        await wait_until(pilot, lambda: any(n.message == said for n in notes(app)))

    run_app(app, scenario)


def notes(app):
    return list(app._notifications)


def test_update_now_button_on_updates_while_home_runs_says_busy_and_starts_nothing():
    runner = FakeFlowRunner([scripted_update()])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        await open_updates(pilot, app)
        await press_within(pilot, "1", "u")
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "3")
        app.screen.query_one(UpdatesTab).query_one("#update", Button).press()
        await wait_until(
            pilot, lambda: any("Another update, check or repair" in n.message for n in notes(app))
        )
        # Nothing more may start: a time window on purpose, not a wait for an event.
        await pilot.pause(0.1)
        assert len(runner.runs) == 1
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_update_button_on_home_while_updates_runs_says_busy_and_starts_nothing():
    from installer.tui.control.home import HomeTab

    runner = FakeFlowRunner([scripted_update()])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        await open_updates(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "1")
        app.screen.query_one(HomeTab).query_one("#update", Button).press()
        await wait_until(
            pilot, lambda: any("Another update, check or repair" in n.message for n in notes(app))
        )
        # Nothing more may start: a time window on purpose, not a wait for an event.
        await pilot.pause(0.1)
        assert len(runner.runs) == 1
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def _held(base, method):
    """A bridge whose ``method`` waits on a thread event until the test releases it."""
    import threading

    class Held(base):
        def __init__(self):
            super().__init__()
            self.gate = threading.Event()
            self.started = threading.Event()

    def slow(self, *args):
        self.started.set()
        self.gate.wait(5)
        return getattr(base, method)(self, *args)

    setattr(Held, method, slow)
    return Held()


def _failed_workers(app):
    return [w for w in app.workers if w.state.name == "ERROR"]


def test_a_late_updates_read_lands_quietly_when_its_panels_are_gone():
    bridge = _held(FakeBridge, "history")
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, bridge.started.is_set)
        tab = app.screen.query_one(UpdatesTab)
        for panel in ("#panel-last", "#panel-schedule", "#panel-history"):
            await tab.query_one(panel).remove()
        bridge.gate.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.is_running and not _failed_workers(app)

    run_app(app, scenario)


def test_a_late_data_read_lands_quietly_when_its_body_is_gone():
    bridge = _held(FakeBridge, "metrics")
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        await wait_until(pilot, lambda: on_top(app, ControlCenter))
        await wait_until(pilot, bridge.started.is_set)
        await app.screen.query_one(DataTab).query_one("#data-body").remove()
        bridge.gate.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.is_running and not _failed_workers(app)

    run_app(app, scenario)


def test_a_missing_widget_while_drawing_shows_the_error_card(monkeypatch):
    from textual.css.query import NoMatches

    def broken(self):
        raise NoMatches("CANARY selector")

    monkeypatch.setattr(UpdatesTab, "_build_last", broken)
    app, _, _ = make_app()

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        shown = texts(tab.query_one("#panel-last"))
        assert "EMB-99" in shown and "NoMatches" in shown and "CANARY" not in shown

    run_app(app, scenario)


def test_a_run_ending_after_its_panel_is_gone_lands_quietly():
    runner = FakeFlowRunner([scripted_update()])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        await tab.query_one("#run-panel").remove()
        runner.release()
        await wait_until(pilot, lambda: not runner.running)
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.is_running and not _failed_workers(app) and not tab.flow_running

    run_app(app, scenario)


# ---- what's new ------------------------------------------------------------------------


def news(tab):
    """The news panel's text, or None while it is hidden."""
    panel = tab.query_one("#panel-news")
    return texts(panel) if panel.display else None


async def press_news(pilot, tab):
    before = len(calls(tab.bridge, "news"))
    tab.query_one("#whats-new", Button).press()
    await wait_until(
        pilot, lambda: len(calls(tab.bridge, "news")) > before and "news" not in tab._inflight
    )
    await wait_until(pilot, lambda: ready(tab))


async def finish(pilot, app, runner, tab, reading=frozenset()):
    """Let the run end, and wait until every tab has read again and only ``reading`` is open.

    The app asks the tabs to read a moment after the run is over, and drops the news then.
    """
    before = len(calls(tab.bridge, "history"))
    runner.release()
    await wait_until(pilot, lambda: len(calls(tab.bridge, "history")) > before)
    await wait_until(pilot, lambda: not tab.flow_running and tab._inflight <= reading)
    if not reading:
        await wait_until(pilot, lambda: not reads_in_flight(app))


def test_whats_new_asks_only_when_pressed_and_r_drops_its_answer():
    bridge = _held(FakeBridge, "news")
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await press_within(pilot, "r")
        await wait_until(pilot, lambda: len(calls(bridge, "history")) >= 2 and not tab._inflight)
        assert news(tab) is None and not bridge.started.is_set()

        button = tab.query_one("#whats-new", Button)
        assert str(button.label) == "What's new"
        await focus_and_press(pilot, button, "enter")
        await wait_until(pilot, bridge.started.is_set)
        await wait_until(pilot, lambda: news(tab) == "Looking…")
        await press_within(pilot, "enter")  # it is looking already
        bridge.gate.set()
        await wait_until(pilot, lambda: news(tab) != "Looking…")
        await wait_until(pilot, lambda: ready(tab))
        shown = news(tab)
        assert shown.splitlines() == [
            "embeddington v0.4.0 is installed; v0.5.0 is out.",
            "- NEW: see what a waiting version brings before you update",
            "- FIX: a slow computer no longer loses an install while the graph is merged",
            "…and 4 more: https://github.com/whiffernet/embeddington/blob/main/CHANGELOG.md",
            "To get it: press Update now.",
        ]
        before = len(calls(bridge, "history"))
        await press_within(pilot, "r")
        await wait_until(
            pilot, lambda: len(calls(bridge, "history")) > before and not tab._inflight
        )
        assert news(tab) is None  # an update may have run since, in the night or elsewhere
        assert len(calls(bridge, "news")) == 1

    run_app(app, scenario)


@pytest.mark.parametrize(
    ("changes", "shown"),
    [
        ({"waiting": False, "notes": [], "more": 0}, "embeddington v0.4.0 is the newest version."),
        ({"waiting": False, "reason": "It can't."}, "It can't."),
        (
            {"notes": ["NEW: [red]a[/red] \x1b[2Jthing"], "more": 0},
            "embeddington v0.4.0 is installed; v0.5.0 is out.\n"
            "- NEW: [red]a[/red] [2Jthing\nTo get it: press Update now.",
        ),
    ],
    ids=["newest", "reason", "untrusted"],
)
def test_whats_new_says_what_the_command_says(changes, shown):
    bridge = FakeBridge()
    bridge.news_data.update(changes)
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await press_news(pilot, tab)
        assert news(tab) == shown

    run_app(app, scenario)


def test_whats_new_offline_is_one_card_and_the_next_press_asks_again():
    bridge = FakeBridge().queue("news", "EMB-13")
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        last = texts(tab.query_one("#panel-last"))
        await press_news(pilot, tab)
        assert "EMB-13" in news(tab)
        assert len(tab.query(CardView)) == 1
        assert texts(tab.query_one("#panel-last")) == last
        assert tab.query_one("#history-table", DataTable).row_count == 12
        await press_news(pilot, tab)
        assert "v0.5.0 is out" in news(tab) and not tab.query(CardView)

    run_app(app, scenario)


def test_whats_new_with_an_odd_answer_shows_a_card():
    bridge = FakeBridge()
    bridge.news_data = {"installed": "v0.4.0"}
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await press_news(pilot, tab)
        assert "EMB-99" in news(tab)

    run_app(app, scenario)


def test_whats_new_is_off_while_an_update_runs_and_gone_after_it():
    runner = FakeFlowRunner([scripted_update()])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await press_news(pilot, tab)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        assert tab.query_one("#whats-new", Button).disabled
        assert news(tab) is None
        await finish(pilot, app, runner, tab)
        assert "The update finished." in texts(tab.query_one("#run-result"))
        assert news(tab) is None and "news" not in tab.data
        await press_news(pilot, tab)
        assert "v0.5.0 is out" in news(tab)

    run_app(app, scenario)


@pytest.mark.parametrize("press_again", ["after it landed", "while it is in flight"])
def test_an_answer_from_before_an_update_is_never_shown(press_again):
    runner = FakeFlowRunner([scripted_update()])
    bridge = _held(FakeBridge, "news")
    read = bridge.news
    bridge.news = lambda: {**read(), "newest": f"answer {len(calls(bridge, 'news'))}"}
    app, _, _ = make_app(bridge, runner)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        shown = []
        draw = tab._build_news
        tab._build_news = lambda: shown.append(tab.data["news"]["newest"]) or draw()
        button = tab.query_one("#whats-new", Button)
        button.press()
        await wait_until(pilot, bridge.started.is_set)
        await press_within(pilot, "u")
        await wait_until(pilot, lambda: runner.blocked)
        assert news(tab) is None
        if press_again == "after it landed":
            bridge.gate.set()
            await wait_until(pilot, lambda: "news" not in tab._inflight)
        await finish(pilot, app, runner, tab, {"news"})
        assert news(tab) is None and not shown

        button.press()
        await wait_until(pilot, lambda: news(tab) is not None)
        if press_again == "while it is in flight":
            assert news(tab) == "Looking…"
            bridge.gate.set()
        await wait_until(pilot, lambda: "answer 2 is out" in news(tab))
        assert shown == ["answer 2"]

    run_app(app, scenario)


@pytest.mark.parametrize(("key", "kept"), [("u", False), ("c", True)], ids=["update", "check"])
def test_a_run_on_home_drops_the_news_at_its_end_and_an_update_at_its_start(key, kept):
    runner = FakeFlowRunner([scripted_update() if key == "u" else [block(), result(0, {})]])
    app, _, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await press_news(pilot, tab)
        before = news(tab)
        await press_within(pilot, "1", key)
        await wait_until(pilot, lambda: runner.blocked)
        await pilot.pause()
        assert news(tab) == (before if kept else None)
        runner.release()
        await wait_until(pilot, lambda: not runner.running and not reads_in_flight(app))
        await wait_until(pilot, lambda: news(tab) is None)

    run_app(app, scenario)


def test_whats_new_while_home_updates_says_busy_and_asks_nothing():
    runner = FakeFlowRunner([scripted_update()])
    app, bridge, _ = make_app(flows=runner)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        await press_within(pilot, "1", "u")
        await wait_until(pilot, lambda: runner.blocked)
        await press_within(pilot, "3")
        tab.query_one("#whats-new", Button).press()
        await wait_until(
            pilot, lambda: any("Another update, check or repair" in n.message for n in notes(app))
        )
        assert news(tab) is None and not calls(bridge, "news")
        runner.release()
        await wait_until(pilot, lambda: not runner.running)

    run_app(app, scenario)


def test_late_news_lands_quietly_when_its_panel_is_gone():
    bridge = _held(FakeBridge, "news")
    app, _, _ = make_app(bridge)

    async def scenario(pilot):
        tab = await open_updates(pilot, app)
        tab.query_one("#whats-new", Button).press()
        await wait_until(pilot, bridge.started.is_set)
        await tab.query_one("#panel-news").remove()
        bridge.gate.set()
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.is_running and not _failed_workers(app)

    run_app(app, scenario)


@pytest.mark.parametrize(
    ("run", "code"),
    [
        ({"code": None, "warnings": ["EMB-52"]}, "EMB-52"),
        ({"code": "EMB-41", "warnings": ["EMB-52"]}, "EMB-41"),
        ({"code": None, "warnings": []}, ""),
        ({"code": None}, ""),  # an older version's entry
        ({"warnings": "odd"}, ""),
    ],
)
def test_the_code_of_a_run_is_what_ended_it_or_what_it_warned_of(run, code):
    assert run_code(run) == code
