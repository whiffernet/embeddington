"""The stack.network_access setting and the network-access change behind it."""

import json

import pytest

from installer.engine import changes, pending, settings
from installer.engine.appliers import NetworkAccess
from installer.engine.levels import Level, Route
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun

CANARY = "CANARYPASS"
KEY = "stack.network_access"
CLOSED = "EMBEDDINGTON_BIND_ADDRESS=127.0.0.1\n"
OPEN = "EMBEDDINGTON_BIND_ADDRESS=0.0.0.0\n"


def _env(ctx, body=""):
    path = ctx.repo_root / "consumer" / ".env"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"ARANGO_ROOT_PASSWORD={CANARY}\n{body}")
    return path


class Compose(FakeRun):
    """compose: ``ps`` says what the containers publish; ``up`` answers ``up``.

    Like the real one, a successful ``up`` publishes on the address in its environment.
    """

    def __init__(self, address=None, up=None):
        super().__init__()
        self.address, self.up = address, up or RunResult(0, "", "")

    def __call__(self, cmd, **kw):
        super().__call__(cmd, **kw)
        if cmd[:4] == ["docker", "compose", "ps", "--format"] and self.address:
            port = {"URL": self.address, "PublishedPort": 6333}
            return RunResult(0, json.dumps({"Service": "qdrant", "Publishers": [port]}), "")
        if cmd[:3] != ["docker", "compose", "up"]:
            return RunResult(1, "", "")
        if self.up.rc == 0:
            self.address = kw["env"]["EMBEDDINGTON_BIND_ADDRESS"]
        return self.up

    @property
    def ups(self):
        return [c for c in self.calls if c["cmd"][:3] == ["docker", "compose", "up"]]


def _view(ctx):
    return next(v for v in settings.view(ctx) if v.key == KEY)


# ---- the setting ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "value", "source"),
    [("", "off", "default"), (CLOSED, "off", "detected"), (OPEN, "on", "detected")],
)
def test_the_view_reads_the_env_file(ctx_factory, body, value, source):
    ctx = ctx_factory(run=Compose())
    _env(ctx, body)
    view = _view(ctx)
    assert (view.value, view.source, view.level) == (value, source, Level.PREVIEW_FIRST)
    assert (view.evidence is None) == (source == "default")


def test_a_hand_edited_env_file_beats_what_was_saved(ctx_factory):
    """settings.toml saying off must never hide ports that .env opens."""
    ctx = ctx_factory(run=Compose())
    _env(ctx, OPEN)
    settings.save(ctx, {KEY: "off"})
    assert (_view(ctx).value, _view(ctx).source) == ("on", "detected")
    _env(ctx, "")
    settings.save(ctx, {KEY: "on"})
    assert (_view(ctx).value, _view(ctx).source) == ("off", "default")


def test_a_chosen_value_that_is_in_place_is_yours(ctx_factory):
    ctx = ctx_factory(run=Compose())
    _env(ctx, OPEN)
    settings.save(ctx, {KEY: "on"})
    assert (_view(ctx).value, _view(ctx).source) == ("on", "you")


def test_only_on_and_off_are_allowed(ctx_factory):
    ctx = ctx_factory(run=Compose())
    _env(ctx)
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, KEY, "0.0.0.0")
    assert exc.value.code == "EMB-72"


def test_opening_waits_for_a_person_when_unattended(ctx_factory):
    run = Compose("127.0.0.1")
    ctx = ctx_factory(run=run, assume_yes=True)
    env = _env(ctx)
    outcome = settings.set_value(ctx, KEY, "on")
    assert outcome.route is Route.QUEUE
    entry = pending.get(ctx, outcome.proposal_id)
    assert (entry.kind, entry.params) == ("network-access", {"value": "on"})
    assert "BIND" not in env.read_text() and run.ups == []


def test_keeping_it_closed_is_saved_at_once_and_touches_no_container(ctx_factory):
    """The notice's "keep it this way": nothing to change, so nothing to approve."""
    run = Compose("127.0.0.1")
    ctx = ctx_factory(run=run, assume_yes=True)
    env = _env(ctx)
    before = env.read_text()
    assert settings.set_value(ctx, KEY, "off").route is Route.APPLY
    assert settings.load(ctx)[KEY] == "off"
    assert env.read_text() == before and run.ups == []


# ---- the change -------------------------------------------------------------------------


def test_registered_as_preview_first():
    assert isinstance(changes.REGISTRY["network-access"], NetworkAccess)
    assert changes.REGISTRY["network-access"].level is Level.PREVIEW_FIRST


def test_opening_says_plainly_what_it_exposes(ctx_factory):
    ctx = ctx_factory(run=Compose("127.0.0.1"))
    _env(ctx, CLOSED)
    preview = NetworkAccess().preview(ctx, {"value": "on"})
    assert preview.before == ["Only this computer can connect to embeddington's databases."]
    after = " ".join(preview.after)
    assert "search model" in after and "no login" in after
    assert "QDRANT__SERVICE__API_KEY" in after and "not encrypted" in after
    assert "delete" not in after  # Qdrant has a key now
    assert any("EMBEDDINGTON_BIND_ADDRESS=0.0.0.0" in s for s in preview.steps)
    assert any("docker compose up -d" in s for s in preview.steps)
    assert f"embeddington settings set {KEY} off" in preview.undo
    assert CANARY not in json.dumps(preview.to_dict())


def test_closing_names_the_way_back(ctx_factory):
    ctx = ctx_factory(run=Compose("0.0.0.0"))
    _env(ctx, OPEN)
    preview = NetworkAccess().preview(ctx, {"value": "off"})
    assert "Other computers" in preview.before[0]
    assert preview.after == ["Only this computer can connect to embeddington's databases."]
    assert f"embeddington settings set {KEY} on" in preview.undo


@pytest.mark.parametrize(
    ("body", "address", "value", "done"),
    [
        (CLOSED, "127.0.0.1", "off", True),
        ("", "127.0.0.1", "off", True),
        # Not running, or docker didn't say: they may come back open, as they were made.
        ("", None, "off", False),
        (CLOSED, None, "off", False),
        ("", "0.0.0.0", "off", False),  # not recreated since the ports became local-only
        (CLOSED, "0.0.0.0", "off", False),
        (OPEN, "0.0.0.0", "off", False),
        (OPEN, "0.0.0.0", "on", True),
        (OPEN, None, "on", True),
        (OPEN, "127.0.0.1", "on", False),
        ("", "0.0.0.0", "on", False),  # open now, but the next start would close it
    ],
)
def test_done_only_when_the_setting_and_the_containers_agree(
    ctx_factory, body, address, value, done
):
    ctx = ctx_factory(run=Compose(address))
    _env(ctx, body)
    assert NetworkAccess().is_done(ctx, {"value": value}) is done
    steps = NetworkAccess().preview(ctx, {"value": value}).steps
    assert (steps == []) is done


def test_the_preview_says_when_it_only_knows_the_setting(ctx_factory):
    ctx = ctx_factory(run=Compose())
    _env(ctx, CLOSED)
    before = NetworkAccess().preview(ctx, {"value": "off"}).before
    assert len(before) == 2 and "aren't running" in before[1]


@pytest.mark.parametrize("odd", ["export {}", " {}", "{} "])
def test_closing_wins_over_a_line_only_compose_understands(ctx_factory, odd):
    run = Compose("0.0.0.0")
    ctx = ctx_factory(run=run, interactive=True)
    _env(ctx, OPEN.replace("EMBEDDINGTON_BIND_ADDRESS", odd.format("EMBEDDINGTON_BIND_ADDRESS")))
    entry = pending.propose(ctx, "network-access", {"value": "off"}, why="")
    done = pending.apply_prepared(ctx, pending.prepare_approval(ctx, entry.id))
    assert done.status == "applied" and run.address == "127.0.0.1"


@pytest.mark.parametrize(("value", "line"), [("on", OPEN), ("off", CLOSED)])
def test_apply_sets_the_line_and_recreates(ctx_factory, value, line):
    run = Compose()
    ctx = ctx_factory(run=run)
    env = _env(ctx, CLOSED if value == "on" else OPEN)
    said = NetworkAccess().apply(ctx, {"value": value})
    assert env.read_text().startswith(f"ARANGO_ROOT_PASSWORD={CANARY}\n{line}")
    assert env.read_text().count("EMBEDDINGTON_BIND_ADDRESS") == 1
    assert [c["cwd"] for c in run.ups] == [ctx.repo_root / "consumer"]
    assert ("Other computers can" if value == "on" else "Only this computer can") in said


@pytest.mark.parametrize("value", ["on", "off"])
def test_an_approved_change_is_saved_as_your_choice(ctx_factory, value):
    """So the notice goes away, and settings shows it as yours, also when approved later."""
    ctx = ctx_factory(run=Compose(), interactive=True)
    _env(ctx, CLOSED if value == "on" else OPEN)
    entry = pending.propose(ctx, "network-access", {"value": value}, why="")
    pending.apply_prepared(ctx, pending.prepare_approval(ctx, entry.id))
    assert settings.load(ctx)[KEY] == value
    assert (_view(ctx).value, _view(ctx).source) == (value, "you")


def test_only_the_latest_answer_waits(ctx_factory):
    ctx = ctx_factory(run=Compose("127.0.0.1"))
    env = _env(ctx, CLOSED)
    first = pending.propose(ctx, "network-access", {"value": "on"}, why="")
    env.write_text(env.read_text().replace(CLOSED, OPEN))
    second = pending.propose(ctx, "network-access", {"value": "off"}, why="")
    assert [p.id for p in pending.list_proposals(ctx)] == [second.id] != [first.id]


def test_a_compose_failure_says_the_line_is_already_changed(ctx_factory):
    run = Compose(up=RunResult(1, "", "port in use"))
    ctx = ctx_factory(run=run)
    env = _env(ctx, CLOSED)
    with pytest.raises(SetupError) as exc:
        NetworkAccess().apply(ctx, {"value": "on"})
    assert exc.value.code == "EMB-31" and OPEN in env.read_text()
    assert "already" in exc.value.friendly and "127.0.0.1" in exc.value.fix
    assert KEY not in settings.load(ctx)


def test_an_env_file_that_cannot_be_written_changes_nothing(ctx_factory):
    run = Compose()
    ctx = ctx_factory(run=run)
    env = _env(ctx)
    env.write_bytes(b"# caf\xe9\n")
    with pytest.raises(SetupError) as exc:
        NetworkAccess().apply(ctx, {"value": "on"})
    assert exc.value.code == "EMB-82" and "Nothing was changed" in exc.value.friendly
    assert run.ups == []


@pytest.mark.parametrize("params", [{}, {"value": "maybe"}, {"value": "on", "x": "1"}])
def test_bad_params_are_refused(ctx_factory, params):
    ctx = ctx_factory(run=Compose())
    _env(ctx)
    with pytest.raises(SetupError) as exc:
        NetworkAccess().preview(ctx, params)
    assert exc.value.code == "EMB-72"


def test_an_older_install_hears_that_qdrant_got_a_key(ctx_factory):
    ctx = ctx_factory(run=Compose("127.0.0.1"), interactive=True)
    _env(ctx, CLOSED)
    said = []
    for value in ("on", "off"):
        entry = pending.propose(ctx, "network-access", {"value": value}, why="")
        done = pending.apply_prepared(ctx, pending.prepare_approval(ctx, entry.id))
        said.append(done.result)
    assert "Qdrant asks for a key now" in said[0] and "Qdrant asks for a key" not in said[1]
