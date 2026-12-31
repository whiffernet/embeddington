"""The demo doubles: canned data for every tab and a scriptable flow runner."""

import asyncio

import pytest
from textual.app import App

from installer.tui import demo
from installer.tui.app import EmbeddingtonApp
from installer.tui.bridge import Bridge, BridgeError, Route
from installer.tui.demo import FakeBridge, FakeFlowRunner, block, line, result, sleep, step
from installer.tui.flows import FlowResult


def _run(coro, timeout=10):
    return asyncio.run(asyncio.wait_for(coro, timeout))


def test_canned_data_covers_every_tab():
    b = FakeBridge()
    assert len(b.cards()) == 1
    assert len(b.pending()) == 1
    assert len(b.offered_releases()) == 3
    assert len(b.history()) == 12
    assert b.findings() and b.plan()["questions"] and b.status()["stack"]
    metrics = b.metrics()
    assert metrics["graph"] and metrics["services"] and metrics["volumes"]
    assert {v.key for v in b.settings()} >= {"ui.theme", "updates.enabled", "updates.time"}
    text, readable = b.logs("arango", 100)
    assert readable and text
    assert b.check_dir("~/embeddington")
    assert b.installed() is True
    assert b.news()["waiting"] and b.news()["notes"]


def test_the_double_has_every_method_of_the_bridge():
    """A screen that calls one the double lacks would break in the demo and nowhere else."""
    public = {name for name in vars(Bridge) if not name.startswith("_")}
    assert "new_round" in public and public <= set(dir(FakeBridge))
    b = FakeBridge()
    b.new_round()
    assert b.calls == []  # nothing to share: every call is answered from the canned data


def test_calls_are_recorded_and_failures_injected():
    b = FakeBridge(fail={"metrics": "EMB-21"})
    b.history(limit=5)
    with pytest.raises(BridgeError) as info:
        b.metrics()
    assert info.value.card["code"] == "EMB-21" and info.value.card["fix"]
    assert b.calls == [("history", (5,)), ("metrics", ())]


def test_set_setting_routes_like_the_engine():
    b = FakeBridge()
    assert b.set_setting("ui.theme", "phosphor").route is Route.APPLY
    assert {v.key: v.value for v in b.settings()}["ui.theme"] == "phosphor"
    # Already so: nothing to preview, so it is saved at once.
    assert b.set_setting("updates.enabled", "on").route is Route.APPLY
    queued = b.set_setting("updates.enabled", "off")
    assert queued.route is Route.QUEUE and queued.proposal_id
    assert queued.proposal_id in [p.id for p in b.pending()]


def test_review_round_trip():
    b = FakeBridge()
    pid = b.pending()[0].id
    prepared = b.prepare(pid)
    assert prepared.preview.title
    lines = []
    assert b.approve(prepared, on_line=lines.append).status == "applied"
    assert lines and b.pending() == []
    assert [p.status for p in b.pending(include_resolved=True)] == ["applied"]


def test_flow_runner_plays_a_script():
    runner = FakeFlowRunner([[line("hello"), step("check", "start"), result(3, {"ok": False})]])
    lines, steps = [], []
    got = _run(runner.run(["install", "--json"], on_line=lines.append, on_step=steps.append))
    assert got == FlowResult(3, {"ok": False})
    assert lines == ["hello"]
    assert [(s["step"], s["state"]) for s in steps] == [("check", "start")]
    assert runner.runs == [["install", "--json"]]


def test_flow_runner_blocks_until_released_or_stopped():
    async def released():
        runner = FakeFlowRunner([[line("a"), block(), line("b"), result(0)]])
        lines = []
        task = asyncio.create_task(runner.run([], on_line=lines.append, on_step=print))
        while not runner.blocked:
            await asyncio.sleep(0.01)
        assert lines == ["a"] and runner.running
        runner.release()
        return await task, lines, runner

    got, lines, runner = _run(released())
    assert got == FlowResult(0, None) and lines == ["a", "b"] and not runner.running

    async def stopped():
        runner = FakeFlowRunner([[block(), result(0)]])
        task = asyncio.create_task(runner.run([], on_line=print, on_step=print))
        while not runner.blocked:
            await asyncio.sleep(0.01)
        await runner.stop()
        return await task, runner

    got, runner = _run(stopped())
    assert got == FlowResult(-15, None) and runner.stops == 1


def test_the_double_refuses_a_second_run_as_the_real_runner_does():
    async def go():
        runner = FakeFlowRunner([[block(), result(3, {})], [result(0)]])
        first = asyncio.create_task(runner.run(["update"], on_line=print, on_step=print))
        while not runner.blocked:
            await asyncio.sleep(0.01)
        with pytest.raises(RuntimeError, match="one run at a time"):
            await runner.run(["check"], on_line=print, on_step=print)
        assert runner.running and runner.runs == [["update"]] and len(runner.scripts) == 1
        runner.release()
        return await first

    assert _run(go()) == FlowResult(3, {})


def test_flow_runner_default_install_script_walks_every_step():
    runner = FakeFlowRunner()
    steps = []
    got = _run(runner.run(["install", "--json"], on_line=lambda _l: None, on_step=steps.append))
    assert got.exit_code == 0 and got.doc["ok"] is True
    assert [s["step"] for s in steps if s["state"] == "done"] == list(demo.INSTALL_STEPS)


def test_sleep_is_cut_short_by_stop():
    async def go():
        runner = FakeFlowRunner([[sleep(30), result(0)]])
        task = asyncio.create_task(runner.run([], on_line=print, on_step=print))
        await asyncio.sleep(0.05)
        await runner.stop()
        return await task

    assert _run(go(), timeout=5) == FlowResult(-15, None)


def test_demo_builds_the_app_from_its_arguments():
    app = demo.build_app(["--theme", "phosphor", "--start", "install"])
    assert isinstance(app, EmbeddingtonApp) and app.start == "install"
    assert {v.key: v.value for v in app.bridge.settings()}["ui.theme"] == "phosphor"
    assert demo.build_app([]).start == "control"
    with pytest.raises(SystemExit):
        demo.build_app(["--theme", "nord"])


def test_queue_scripts_the_next_calls_then_behaves_as_usual():
    import pytest

    from installer.tui.bridge import BridgeError, Preview

    bridge = FakeBridge().queue("prepare", "EMB-72", None)
    with pytest.raises(BridgeError) as err:
        bridge.prepare("updates-schedule-3f9a1c")
    assert err.value.card["code"] == "EMB-72"
    assert bridge.prepare("updates-schedule-3f9a1c").preview.title.startswith("Turn on")
    new = Preview("Other", [], [], [], None, "u")
    bridge.queue("prepare", new)
    assert bridge.prepare("updates-schedule-3f9a1c").preview is new
    assert bridge.scripted["prepare"] == []


@pytest.mark.parametrize(
    "end, printed",
    [
        ("uninstall", "This was the demo: nothing was removed, and nothing is uninstalled.\n"),
        (None, ""),
    ],
)
def test_the_demo_never_leads_to_an_uninstall(monkeypatch, nothing_real, capsys, end, printed):
    async def ended(self, **_how):
        self.exit(end)
        return self.return_value

    monkeypatch.setattr(App, "run_async", ended)
    assert demo.main([]) == 0
    assert capsys.readouterr().out == printed
