"""The bridge: engine reads and writes for the app, with every failure turned into a card."""

import dataclasses

import pytest

from installer import uninstall
from installer.engine import changes, history, pending, settings
from installer.engine.levels import Level, Route
from installer.errors import SetupError
from installer.runner import RunResult
from installer.tui import bridge
from installer.tui.bridge import Bridge, BridgeError, quiet_context
from installer.tui.demo import FakeBridge
from tests.installer.conftest import FakeRun
from tests.installer.engine.conftest import FIXED_NOW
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
