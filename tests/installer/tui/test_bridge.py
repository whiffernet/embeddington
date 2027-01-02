"""The bridge: engine reads and writes for the app, with every failure turned into a card."""

import asyncio
import copy
import dataclasses
import threading
from concurrent.futures import Future

import pytest

from installer import launchd, uninstall
from installer.engine import changes, history, pending, reading, settings
from installer.engine.levels import Level, Route
from installer.errors import SetupError
from installer.runner import RunResult, TimeoutExpired
from installer.tui import bridge
from installer.tui.bridge import Bridge, BridgeError, LineSink, quiet_context
from installer.tui.demo import FakeBridge
from tests.installer.conftest import FakeRun, Hangs, write_agent
from tests.installer.engine.conftest import FIXED_NOW
from tests.installer.test_windows_side import small_drive
from tests.installer.test_windows_task import ENV
from tests.installer.tui.conftest import WAIT, HeldReads
from tests.installer.uninstall_box import Box


def _boom(_prompt=""):
    raise AssertionError("the bridge prompted")


@pytest.fixture
def preview_setting(monkeypatch, fake):
    """A preview-first setting whose change is the engine tests' FakeChange."""
    spec = settings.SettingSpec(
        key="fake.cap",
        label="Fake cap",
        level=Level.PREVIEW_FIRST,
        changeable=True,
        default=lambda ctx: "1G",
        detect=lambda ctx: None,
        validate=lambda raw: raw,
        change_kind=fake.kind,
        help="a fake",
    )
    monkeypatch.setitem(settings.SETTINGS, spec.key, spec)
    return fake


def test_set_setting_never_prompts(ctx_factory, preview_setting):
    # A person is at the terminal, but the app has its own review: the CLI's prompt must
    # never run, so a preview-first change waits in Pending.
    ctx = ctx_factory(interactive=True, input_fn=_boom)
    out = Bridge(ctx).set_setting("fake.cap", "2G")
    assert out.route is Route.QUEUE
    assert out.proposal_id and out.proposal_id.startswith("fake-thing-")
    assert preview_setting.applied == []
    assert [p.id for p in pending.list_proposals(ctx)] == [out.proposal_id]


def test_set_setting_just_do_it_applies(ctx_factory):
    ctx = ctx_factory(interactive=True, input_fn=_boom)
    out = Bridge(ctx).set_setting("ui.theme", "phosphor")
    assert (out.route, out.value) == (Route.APPLY, "phosphor")
    assert settings.load(ctx) == {"ui.theme": "phosphor"}


@pytest.mark.parametrize(
    "raised,code",
    [
        (SetupError("EMB-71", "settings.toml can't be read.", "Fix the file."), "EMB-71"),
        (RuntimeError("CANARY-secret-text"), "EMB-99"),
    ],
)
def test_errors_become_bridge_errors_with_cards(ctx_factory, monkeypatch, raised, code):
    def explode(*_a, **_kw):
        raise raised

    monkeypatch.setattr(history, "read", explode)
    with pytest.raises(BridgeError) as info:
        Bridge(ctx_factory()).history()
    card = info.value.card
    assert card["code"] == code
    assert {"code", "summary", "fix", "fix_command", "evidence", "anchor"} <= set(card)
    assert "CANARY" not in card["summary"]  # an unexpected error names only its type


def test_every_read_is_guarded(ctx_factory, monkeypatch):
    # Each method a screen calls fails as a BridgeError, never as the raw exception.
    b = Bridge(ctx_factory())

    def explode(*_a, **_kw):
        raise RuntimeError("boom")

    for target, name in [
        ("installer.engine.findings.collect_findings", "findings"),
        ("installer.engine.metrics.collect", "metrics"),
        ("installer.engine.code_news.look", "news"),
        ("installer.engine.settings.view", "settings"),
        ("installer.engine.pending.list_proposals", "pending"),
        ("installer.engine.cards.recent_cards", "cards"),
        ("installer.release_choice.read_offered", "offered_releases"),
        ("installer.uninstall.survey", "uninstall_list"),
    ]:
        monkeypatch.setattr(target, explode)
        with pytest.raises(BridgeError):
            getattr(b, name)()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_the_uninstall_list_is_the_commands_own(tmp_path, ctx_factory, nothing_real, platform):
    box = Box(tmp_path)
    found = uninstall.survey(box.run, box.repo, **box.where(platform))
    listed = Bridge(ctx_factory(run=box.run, platform=platform)).uninstall_list()
    assert listed == {
        "items": [
            {"label": i.label, "detail": i.detail, "kind": i.kind, "word": i.word}
            for i in found.items
        ],
        "unseen": [],
    }
    assert f"the clone at {box.repo}" in {item["label"] for item in listed["items"]}
    assert box.run.strangers == []


def test_the_uninstall_list_names_what_it_couldnt_see(tmp_path, ctx_factory, nothing_real):
    box = Box(tmp_path, {"crontab -l": RunResult(1, "", "crontab: permission denied")})
    listed = Bridge(ctx_factory(run=box.run, platform="darwin")).uninstall_list()
    assert listed["unseen"] == [uninstall.CRONTAB_UNREAD]


def test_the_crontab_stays_with_the_engine(tmp_path, ctx_factory, nothing_real):
    mine = "5 5 * * * mine --token canary\n"
    box = Box(tmp_path, {"crontab -l": RunResult(0, mine, "")})
    listed = Bridge(ctx_factory(run=box.run)).uninstall_list()
    assert "canary" not in repr(listed)


def test_the_demos_uninstall_list_reads_like_a_real_one(tmp_path, ctx_factory, nothing_real):
    box = Box(tmp_path, {"claude mcp get": RunResult(0, "embeddington: here", "")})
    real = Bridge(ctx_factory(run=box.run, platform="darwin")).uninstall_list()
    canned = FakeBridge().uninstall_list()
    assert canned.keys() == real.keys()
    both = [item for item in canned["items"] if item in real["items"]]
    assert len(both) >= 5  # the rest names folders, or is on the demo's Mac only
    assert all(item.keys() == real["items"][0].keys() for item in canned["items"])


def test_quiet_context_forces_stream_false(ctx_factory):
    fake_run = FakeRun([RunResult(0, "pulled 1\npulled 2\n", "warn 3\n"), RunResult(0, "a", "")])
    lines = []
    quiet = quiet_context(ctx_factory(run=fake_run), lines.append)
    quiet.run(["docker", "compose", "pull"], stream=True)
    assert fake_run.calls[0]["stream"] is False
    assert lines == ["pulled 1", "pulled 2", "warn 3"]
    # A captured (non-streamed) run's output is the engine's to parse, never shown: it can
    # be config text with values in it.
    quiet.run(["docker", "inspect", "x"])
    assert fake_run.calls[1]["stream"] is False
    assert lines == ["pulled 1", "pulled 2", "warn 3"]
    quiet.console.print("[bold]Restarting[/bold] the graph store")
    assert lines[-1] == "Restarting the graph store"
    assert quiet.interactive is True
    with pytest.raises(Exception):
        quiet.input_fn("Apply this change? ")


def test_approve_uses_quiet_context(ctx_factory, fake):
    # The context the app was built with is not interactive here, and its input would fail
    # the test: approve still applies, because it runs on the quiet context.
    ctx = ctx_factory(interactive=False, input_fn=_boom)
    proposal = pending.propose(ctx, fake.kind, {"value": "on"}, why="testing")
    b = Bridge(ctx)
    prepared = b.prepare(proposal.id)
    lines = []
    done = b.approve(prepared, on_line=lines.append)
    assert done.status == "applied"
    assert fake.applied == [{"value": "on"}]


def test_approve_passes_lines_and_no_prompt(ctx_factory, monkeypatch):
    seen = {}

    def apply_prepared(ctx, prepared):
        seen["ctx"] = ctx
        ctx.run(["docker", "compose", "up"], stream=True)
        return "applied"

    monkeypatch.setattr(pending, "apply_prepared", apply_prepared)
    fake_run = FakeRun([RunResult(0, "Started\n", "")])
    lines = []
    assert Bridge(ctx_factory(run=fake_run)).approve(object(), on_line=lines.append) == "applied"
    assert lines == ["Started"]
    assert fake_run.calls[0]["stream"] is False
    assert seen["ctx"].interactive is True
    with pytest.raises(Exception):
        seen["ctx"].input_fn("?")


@pytest.mark.parametrize("fails", [False, True])
def test_approve_hands_on_a_last_line_without_a_newline(ctx_factory, monkeypatch, fails):
    kept = []

    def apply_prepared(ctx, prepared):
        kept.append(ctx)  # else the sink is closed when nothing holds it any more
        ctx.console.print("Writing the file")
        ctx.console.print("Loading it", end="")
        assert lines == ["Writing the file"]  # not while more of it may come
        if fails:
            raise RuntimeError("the change failed")
        return "applied"

    monkeypatch.setattr(pending, "apply_prepared", apply_prepared)
    lines = []
    b = Bridge(ctx_factory())
    if fails:
        with pytest.raises(BridgeError):
            b.approve(object(), on_line=lines.append)
    else:
        assert b.approve(object(), on_line=lines.append) == "applied"
    assert lines == ["Writing the file", "Loading it"]


@pytest.mark.parametrize("fails", [False, True])
def test_a_last_line_nobody_takes_changes_no_outcome(ctx_factory, monkeypatch, fails):
    def apply_prepared(ctx, prepared):
        ctx.console.print("Loading it", end="")
        if fails:
            raise SetupError("EMB-82", "The change failed.", "Try again.")
        return "applied"

    def gone(_line):
        raise RuntimeError("the app is closing")

    monkeypatch.setattr(pending, "apply_prepared", apply_prepared)
    b = Bridge(ctx_factory())
    if fails:
        with pytest.raises(BridgeError) as caught:
            b.approve(object(), on_line=gone)
        assert caught.value.card["code"] == "EMB-82"
    else:
        assert b.approve(object(), on_line=gone) == "applied"


@pytest.mark.parametrize(
    ("written", "handed_on"),
    [
        ((), []),
        (("",), []),
        (("one\n",), ["one"]),
        (("one\n", "\n"), ["one", ""]),
        (("one\ntw", "o"), ["one", "two"]),
    ],
)
def test_a_closed_line_sink_has_handed_on_every_line_once(written, handed_on):
    lines = []
    sink = LineSink(lines.append)
    for text in written:
        sink.write(text)
    sink.close()
    sink.close()
    del sink  # the finalizer of a file closes it too
    assert lines == handed_on


def test_prepare_and_reject_reach_pending(ctx_factory, fake):
    ctx = ctx_factory()
    proposal = pending.propose(ctx, fake.kind, {"value": "on"}, why="testing")
    b = Bridge(ctx)
    assert b.prepare(proposal.id).proposal.id == proposal.id
    assert [p.id for p in b.pending()] == [proposal.id]
    assert b.reject(proposal.id).status == "rejected"
    assert b.pending() == []
    assert [p.status for p in b.pending(include_resolved=True)] == ["rejected"]
    with pytest.raises(BridgeError) as info:
        b.prepare(proposal.id)
    assert info.value.card["code"] == "EMB-81"


def test_installed_reads_the_breadcrumb(ctx_factory, tmp_path):
    ctx = ctx_factory()
    b = Bridge(ctx)
    assert b.installed() is False
    pointer = ctx.state_dir() / "install_path"
    pointer.parent.mkdir(parents=True, exist_ok=True)
    pointer.write_text(str(tmp_path / "elsewhere") + "\n")
    assert b.installed() is False
    pointer.write_text(str(ctx.repo_root) + "\n")
    assert b.installed() is True


@pytest.mark.parametrize("platform", ["wsl2", "linux", "darwin"])
def test_on_wsl2_is_what_the_context_says(ctx_factory, platform):
    assert Bridge(ctx_factory(platform=platform)).on_wsl2() is (platform == "wsl2")


def test_reads_return_engine_values(ctx_factory, monkeypatch):
    ctx = ctx_factory()
    b = Bridge(ctx)
    assert b.history() == []
    history.record(
        ctx.state_dir(),
        flow="update",
        ok=True,
        code=None,
        started=FIXED_NOW,
        finished=FIXED_NOW,
        actor="you",
        points=10,
        entities=5,
    )
    assert [(r["flow"], r["points"]) for r in b.history()] == [("update", 10)]
    assert b.cards() == []
    assert [v.key for v in b.settings()][0] == "ui.theme"
    checks = b.check_dir(str(ctx.home / "embeddington"))
    assert checks and all(c.level in ("ok", "warn", "refuse") for c in checks)
    monkeypatch.setattr("installer.engine.bundle.status_document", lambda c, deps=None: {"s": 1})
    assert b.status() == {"s": 1}


@pytest.mark.parametrize("took_it", [True, False])
def test_bundle_writes_file_and_reports_the_engine_clipboard(ctx_factory, monkeypatch, took_it):
    """bundle() writes the file, offers the text to the engine clipboard, says if it took it."""
    monkeypatch.setattr("installer.engine.bundle.build_bundle", lambda c, deps=None: "# bundle\n")
    offered = []
    monkeypatch.setattr(
        "installer.engine.bundle.copy_to_clipboard",
        lambda c, text: offered.append(text) or took_it,
    )
    path, text, copied = Bridge(ctx_factory()).bundle()
    assert text == "# bundle\n"
    assert path.read_text() == "# bundle\n"
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert offered == ["# bundle\n"]
    assert copied is took_it


def test_engine_names_are_reexported():
    for name in (
        "one_line",
        "clean",
        "INSTALL_STEPS",
        "UPDATE_STEPS",
        "write_private",
        "Finding",
        "Proposal",
        "Preview",
        "PreparedApproval",
        "SettingView",
        "SetOutcome",
        "Route",
        "Offered",
        "PathCheck",
        "THEME_NAMES",
        "normalize_time",
        "human_size",
        "status_words",
    ):
        assert name in bridge.__all__ and hasattr(bridge, name), name
    assert bridge.Preview is changes.Preview
    assert bridge.THEME_NAMES == settings.THEMES


def test_offline_release_index_is_a_download_card(ctx_factory):
    import urllib.error

    def offline(url, timeout=5):
        raise urllib.error.URLError(ConnectionRefusedError(111, "Connection refused"))

    ctx = dataclasses.replace(ctx_factory(), http_get=offline)
    with pytest.raises(BridgeError) as info:
        Bridge(ctx).offered_releases()
    card = info.value.card
    assert card["code"] == "EMB-41"
    assert "internet connection" in card["fix"]


def test_retires_on_reads_the_saved_feed_end_date(ctx_factory):
    ctx = ctx_factory()
    b = Bridge(ctx)
    assert b.retires_on() is None
    marker = ctx.state_dir() / "legacy_retires_on"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("2027-03-01\n")
    assert b.retires_on() == "2027-03-01"


def test_retires_on_falls_back_to_the_built_in_date_on_an_install(ctx_factory):
    ctx = ctx_factory()
    cursor = ctx.state_dir() / ".cursor"
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text("c0ffee\n")
    assert Bridge(ctx).retires_on() == "2027-03-10"


def test_retires_on_failure_is_a_bridge_error(ctx_factory, monkeypatch):
    def explode(*_a, **_kw):
        raise RuntimeError("boom")

    monkeypatch.setattr("installer.import_step.legacy_retires_on", explode)
    with pytest.raises(BridgeError):
        Bridge(ctx_factory()).retires_on()


# ---- release_state: the engine's own definition of what the install holds ----------------


def test_release_state_reads_modes_and_last_updates(ctx_factory):
    from consumer.releases import state as release_state

    ctx = ctx_factory()
    last = {"at": "2026-12-12T06:00:00+00:00", "outcome": "updated", "applied": 2}
    release_state.save(
        ctx.state_dir(),
        release_state.ReleaseState(
            default_release="b",
            held={
                "a": release_state.HeldRelease("a", "follow-current", "c1", last),
                "b": release_state.HeldRelease("b", "pinned", "c2"),
            },
        ),
    )
    assert Bridge(ctx).release_state() == {
        "install": "releases",
        "default": "b",
        "held": {
            "a": {"mode": "follow-current", "last_update": last},
            "b": {"mode": "pinned", "last_update": None},
        },
    }


def test_release_state_says_single_release_only_with_the_legacy_cursor(ctx_factory):
    ctx = ctx_factory()
    fresh = Bridge(ctx).release_state()
    assert fresh == {"install": "none", "default": None, "held": {}}  # nothing installed
    cursor = ctx.state_dir() / ".cursor"
    cursor.parent.mkdir(parents=True, exist_ok=True)
    cursor.write_text("abc\n")
    single = Bridge(ctx).release_state()
    assert single == {"install": "single-release", "default": None, "held": {}}


def test_release_state_of_a_damaged_record_is_the_engines_card(ctx_factory):
    ctx = ctx_factory()
    path = ctx.state_dir() / "releases" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    with pytest.raises(BridgeError) as caught:
        Bridge(ctx).release_state()
    assert caught.value.card["code"] == "EMB-92"


# ---- one read per round of refreshing ----------------------------------------------------

SHARED = {
    "metrics": "installer.engine.metrics.collect",
    "status": "installer.engine.bundle.status_document",
}


@pytest.fixture
def held():
    """Reads the test holds; they end with it, also when it fails half-way."""
    reads = HeldReads({"graph": [{"release": "a", "points": 5}]})
    yield reads
    reads.open_all()


def in_a_thread(call):
    """Make ``call`` in a thread of its own, as a tab does; a future for what comes of it.

    A daemon thread: a caller that waits for ever fails its test, and doesn't keep pytest from
    ending.
    """
    outcome = Future()

    def run():
        try:
            outcome.set_result(call())
        except BaseException as exc:  # noqa: BLE001 - the test looks at it
            outcome.set_exception(exc)

    threading.Thread(target=run, daemon=True).start()
    return outcome


def ask_together(b, name, held, joined, callers=5):
    """Ask for ``name`` from ``callers`` threads while its first read is held.

    Returns:
        One future per caller, the one that reads first. All of them are waiting.
    """
    asked = [in_a_thread(getattr(b, name))]
    assert held.began[0].wait(WAIT)
    asked += [in_a_thread(getattr(b, name)) for _ in range(callers - 1)]
    assert joined.wait_for(callers - 1), "a caller didn't wait for the read that is going"
    return asked


@pytest.mark.parametrize("name", SHARED)
def test_whoever_asks_in_one_round_shares_one_read(ctx_factory, monkeypatch, held, joined, name):
    monkeypatch.setattr(SHARED[name], held)
    b = Bridge(ctx_factory())
    b.new_round()
    asked = ask_together(b, name, held, joined)
    held.let_go[0].set()
    answers = [one.result(WAIT) for one in asked]
    answers.append(getattr(b, name)())  # a tab that is opened late, in the same round
    assert held.count == 1
    assert all(one == answers[0] and one["n"] == 1 for one in answers)
    assert len({id(one) for one in answers}) == len(answers)


@pytest.mark.parametrize("name", SHARED)
def test_what_one_caller_changes_no_other_sees(ctx_factory, monkeypatch, held, name):
    monkeypatch.setattr(SHARED[name], held)
    held.open_all()
    b = Bridge(ctx_factory())
    b.new_round()
    read, given = getattr(b, name)(), getattr(b, name)()  # who read it, and who was given it
    as_read = copy.deepcopy(read)
    for mine in (read, given):
        mine["graph"][0]["points"] = -1
        mine["graph"].append("mine")
        del mine["n"]
        assert getattr(b, name)() == as_read
    assert held.count == 1


@pytest.mark.parametrize("name", SHARED)
def test_a_new_round_never_gets_the_answer_of_a_read_from_before_it(
    ctx_factory, monkeypatch, held, joined, name
):
    monkeypatch.setattr(SHARED[name], held)
    b = Bridge(ctx_factory())
    b.new_round()
    before = ask_together(b, name, held, joined, callers=3)
    b.new_round()  # something changed, and the read from before it is still going
    after = in_a_thread(getattr(b, name))
    assert held.began[1].wait(WAIT), "the new round didn't read for itself"
    held.let_go[1].set()
    assert after.result(WAIT)["n"] == 2
    assert not any(one.done() for one in before)
    held.let_go[0].set()  # the old read ends last
    assert [one.result(WAIT)["n"] for one in before] == [1, 1, 1]
    assert getattr(b, name)()["n"] == 2
    assert held.count == 2


@pytest.mark.parametrize("name", SHARED)
def test_a_finished_read_is_not_kept_longer_than_its_round(ctx_factory, monkeypatch, held, name):
    monkeypatch.setattr(SHARED[name], held)
    held.open_all()
    b = Bridge(ctx_factory())
    seen = []
    for _ in range(2):
        b.new_round()
        seen += [getattr(b, name)()["n"], getattr(b, name)()["n"]]
    assert seen == [1, 1, 2, 2]


@pytest.mark.parametrize("name", SHARED)
@pytest.mark.parametrize(
    "raised,code",
    [
        (SetupError("EMB-21", "The runtime didn't answer.", "Start it."), "EMB-21"),
        (RuntimeError("CANARY-secret-text"), "EMB-99"),
    ],
)
def test_a_failed_read_is_everyones_card_until_the_next_round(
    ctx_factory, monkeypatch, capsys, held, joined, name, raised, code
):
    monkeypatch.setattr(SHARED[name], held)
    held.fail[1] = raised
    b = Bridge(ctx_factory())
    b.new_round()
    asked = ask_together(b, name, held, joined)
    held.let_go[0].set()
    errors = [one.exception(WAIT) for one in asked]
    with pytest.raises(BridgeError) as late:
        getattr(b, name)()
    errors.append(late.value)
    assert held.count == 1  # not asked again within the round
    assert all(type(one) is BridgeError and one.card["code"] == code for one in errors)
    assert all(one.card == errors[0].card for one in errors)
    # An exception of its own for each: one that is raised in several threads collects tracebacks.
    assert len({id(one) for one in errors}) == len({id(one.card) for one in errors}) == 6
    assert all(one.__cause__ is not None for one in errors)
    # What nobody expected is printed for whoever looks into it: once, not once per tab.
    assert capsys.readouterr().err.count("RuntimeError: CANARY") == (code == "EMB-99")
    b.new_round()
    held.let_go[1].set()
    assert getattr(b, name)()["n"] == 2


def test_what_one_caller_does_to_a_card_no_other_sees(ctx_factory, monkeypatch, held):
    monkeypatch.setattr(SHARED["metrics"], held)
    held.fail[1] = SetupError("EMB-21", "The runtime didn't answer.", "Start it.")
    held.open_all()
    b = Bridge(ctx_factory())
    b.new_round()
    for _ in range(3):  # who read it, and who was given it
        with pytest.raises(BridgeError) as caught:
            b.metrics()
        assert caught.value.card["code"] == "EMB-21"
        caught.value.card.clear()
    assert held.count == 1


def test_a_read_that_ends_in_no_ordinary_way_leaves_nobody_waiting(
    ctx_factory, monkeypatch, held, joined
):
    monkeypatch.setattr(SHARED["metrics"], held)
    held.fail[1] = SystemExit(2)
    b = Bridge(ctx_factory())
    b.new_round()
    asked = ask_together(b, "metrics", held, joined)
    held.let_go[0].set()
    assert [type(one.exception(WAIT)) for one in asked] == [SystemExit] * 5


def test_only_who_asks_for_the_same_waits_for_a_shared_read(ctx_factory, monkeypatch, held):
    monkeypatch.setattr(SHARED["metrics"], held)
    monkeypatch.setattr(SHARED["status"], lambda ctx, deps=None: {"status": True})
    b = Bridge(ctx_factory())
    b.new_round()
    metrics = in_a_thread(b.metrics)
    assert held.began[0].wait(WAIT)
    assert in_a_thread(b.status).result(WAIT) == {"status": True}
    in_a_thread(b.new_round).result(WAIT)  # the event loop calls this: it may never block
    assert not metrics.done()


@pytest.mark.parametrize("name", SHARED)
def test_before_the_first_round_every_call_reads_for_itself(ctx_factory, monkeypatch, held, name):
    monkeypatch.setattr(SHARED[name], held)
    held.open_all()
    b = Bridge(ctx_factory())
    assert [getattr(b, name)()["n"] for _ in range(3)] == [1, 2, 3]


# ---- the app leaves while something is read ----------------------------------------------

ONLY_READ = {
    "findings": ("findings.collect_findings", ()),
    "plan": ("plan.build_install_plan", ()),
    "status": ("bundle.status_document", ()),
    "metrics": ("metrics.collect", ()),
    "news": ("code_news.look", ()),
    "settings": ("settings.view", ()),
    "prepare": ("pending.prepare_approval", ("some-id",)),
    "bundle": ("bundle.build_bundle", ()),
    "logs": ("bundle.logs_report", ("qdrant", 10)),
}
CHANGE = {
    "set_setting": ("settings.set_value", ("ui.theme", "phosphor")),
    "approve": ("pending.apply_prepared", (None,)),
    "reject": ("pending.reject", ("some-id",)),
}


@pytest.mark.parametrize("name", [*ONLY_READ, *CHANGE, "uninstall_list"])
def test_only_what_reads_is_ended_with_the_app(ctx_factory, monkeypatch, name):
    """A change that is going keeps its own rules: it is never among what the app ends."""
    where, args = {**ONLY_READ, **CHANGE, "uninstall_list": ("", ())}[name]
    where = f"installer.engine.{where}" if where else "installer.uninstall.survey"
    started = []

    def engine(given, *_args, **_how):
        getattr(given, "run", given)(["program"])
        raise RuntimeError("the engine got this far")

    monkeypatch.setattr(where, engine)
    ctx = ctx_factory(run=lambda _cmd, **how: started.append(how) or RunResult(0, "", ""))
    door = Bridge(ctx)
    with pytest.raises(BridgeError):
        getattr(door, name)(*args)
    [how] = started
    changes_something = name in CHANGE
    assert (how.get("among") is None) == changes_something
    assert bool(how.get("own_session")) != changes_something

    door.end_reads()
    with pytest.raises(BridgeError if changes_something else asyncio.CancelledError):
        getattr(door, name)(*args)
    assert len(started) == (2 if changes_something else 1)


def test_the_clipboard_tool_outlives_the_app(ctx_factory, monkeypatch):
    """On Linux it stays there to hand the text over, so it isn't one of the readings."""
    given = []
    monkeypatch.setattr("installer.engine.bundle.build_bundle", lambda _ctx, deps=None: "text")
    monkeypatch.setattr(
        "installer.engine.bundle.copy_to_clipboard", lambda ctx, _text: given.append(ctx) or True
    )
    ctx = ctx_factory()
    Bridge(ctx).bundle()
    assert given == [ctx]


def test_everyone_who_waits_for_a_shared_read_is_let_go(ctx_factory, monkeypatch, held, joined):
    monkeypatch.setattr(SHARED["status"], held)
    held.fail[1] = reading.Left()
    door = Bridge(ctx_factory())
    door.new_round()
    callers = [in_a_thread(door.status) for _ in range(3)]
    assert joined.wait_for(2)
    held.open_all()
    for caller in callers:
        assert isinstance(caller.exception(WAIT), asyncio.CancelledError)


def test_a_change_whose_look_ran_out_of_time_says_what_did_not_answer(ctx_factory, monkeypatch):
    ctx = ctx_factory(run=Hangs(lambda *_a, **_k: RunResult(0, "", ""), "crontab"))
    monkeypatch.setattr(pending, "prepare_approval", lambda c, _id: c.run(["crontab", "-l"]))
    with pytest.raises(BridgeError) as late:
        Bridge(ctx).prepare("an-id")
    assert late.value.card["code"] == "EMB-62"
    assert late.value.card["summary"] == "Your crontab couldn't be read within 30 seconds."


def test_saving_a_time_ends_when_the_crontab_never_answers(ctx_factory):
    """Its reads have a limit, so the app can always be closed. What it writes has none."""
    hangs = Hangs(lambda *_a, **_k: RunResult(0, "", ""), "crontab -l")
    ctx = ctx_factory(run=hangs)
    with pytest.raises(BridgeError) as late:
        Bridge(ctx).set_setting("updates.time", "03:00")
    assert late.value.card["code"] == "EMB-62"
    assert {limit for _cmd, limit, _own in hangs.calls} == {reading.COMMAND_SECONDS}

    line = "0 6 * * * cd /x && .venv/bin/embeddington-setup --yes\n"
    ran = Hangs(lambda cmd, **_k: RunResult(0, line if cmd[-1] == "-l" else "", ""))
    Bridge(ctx_factory(run=ran)).set_setting("updates.time", "03:00")
    assert {(cmd == "crontab -l", limit) for cmd, limit, _own in ran.calls} == {
        (True, reading.COMMAND_SECONDS),
        (False, None),
    }


@pytest.mark.parametrize(("key", "value"), [("updates.enabled", "off"), ("updates.enabled", "on")])
def test_a_schedule_that_was_not_read_is_not_taken_for_none(ctx_factory, key, value):
    hangs = Hangs(lambda *_a, **_k: RunResult(0, "", ""), "crontab -l")
    ctx = ctx_factory(run=hangs)
    with pytest.raises(BridgeError) as late:
        Bridge(ctx).set_setting(key, value)
    assert late.value.card["code"] == "EMB-62" and "didn't answer" in late.value.card["summary"]
    assert settings.load(ctx) == {} and pending.list_proposals(ctx) == []


def test_a_mac_that_does_not_say_who_is_logged_in_keeps_the_old_time(ctx_factory):
    hangs = Hangs(lambda *_a, **_k: RunResult(0, "", ""), "launchctl print")
    ctx = ctx_factory(platform="darwin", run=hangs)
    write_agent(ctx.home)
    before = launchd.agent_path(ctx.home).read_bytes()
    with pytest.raises(BridgeError) as late:
        Bridge(ctx).set_setting("updates.time", "03:00")
    assert late.value.card["code"] == "EMB-62" and late.value.card["summary"] == (
        "`launchctl print` didn't answer within 30 seconds, so the launchd agent wasn't changed."
    )
    assert launchd.agent_path(ctx.home).read_bytes() == before and settings.load(ctx) == {}
    assert not [cmd for cmd, _limit, _own in hangs.calls if "bootout" in cmd]


def test_a_crontab_line_that_was_not_read_first_changes_nothing(ctx_factory):
    """The agent would run at the new time, and the line at the old one, with no word of it."""
    line, reads = "0 6 * * * cd /x && .venv/bin/embeddington-setup --yes\n", []

    def run(cmd, **_how):
        if cmd == ["crontab", "-l"]:
            reads.append(cmd)
            if len(reads) == 1:
                raise TimeoutExpired(cmd, 30)
            return RunResult(0, line, "")
        return RunResult(0, "", "")

    ctx = ctx_factory(platform="darwin", run=run)
    write_agent(ctx.home)
    before = launchd.agent_path(ctx.home).read_bytes()
    with pytest.raises(BridgeError) as late:
        Bridge(ctx).set_setting("updates.time", "03:00")
    assert late.value.card["code"] == "EMB-62"
    assert launchd.agent_path(ctx.home).read_bytes() == before and settings.load(ctx) == {}


def test_wsl2_counts_the_windows_drive_and_asks_once_a_refresh(ctx_factory, monkeypatch):
    """The Paths tab checks the folder while the other tabs read the metrics."""
    played = small_drive(monkeypatch)

    def run(cmd, *, among=None, **how):
        if cmd[0].endswith("powershell.exe"):
            assert among is not None  # closing the app ends it
            return played(cmd, **how)
        return RunResult(1, "", "no")

    b = Bridge(ctx_factory(run=run, platform="wsl2", env=ENV))
    disk = next(c for c in b.check_dir("~/new") if c.name == "disk")
    assert disk.level == "refuse" and "2 GB free on the Windows drive" in disk.message
    assert b.metrics()["disk_free_bytes"] == 2 * 2**30
    assert len(played.calls) == 1
