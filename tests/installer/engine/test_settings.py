"""Settings: the registry, sources and levels, the TOML file, and the settings verbs."""

import dataclasses
import io
import json
import re
import tomllib
from argparse import Namespace

import pytest
from rich.console import Console

from installer import command
from installer.engine import changes, jsonout, settings, verbs
from installer.engine.levels import Level, Route
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun, write_agent
from tests.installer.engine.conftest import FakeChange
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps


class ByCommand(FakeRun):
    """A FakeRun that answers by command: crontab text, a docker context name, else rc 1."""

    def __init__(self, crontab=None, docker=None):
        super().__init__()
        self.crontab, self.docker = crontab, docker

    def __call__(self, cmd, **kw):
        super().__call__(cmd, **kw)
        if cmd[:2] == ["crontab", "-l"] and self.crontab is not None:
            return RunResult(0, self.crontab, "")
        if self.docker is not None and cmd[0] == "/usr/bin/docker":
            if cmd[1:3] == ["context", "ls"]:
                return RunResult(0, f"{self.docker}\ttrue\n", "")
            if "info" in cmd:
                return RunResult(0, "27.1.1\n", "")
        return RunResult(1, "", "not here")


def by_key(ctx):
    return {v.key: v for v in settings.view(ctx)}


def test_view_shows_source_default_detected_and_you(ctx_factory):
    crontab = "45 5 * * * cd /x && .venv/bin/embeddington-setup --yes\n"
    ctx = ctx_factory()
    assert settings.set_value(ctx, "ui.theme", "synthwave").value == "synthwave"
    ctx = dataclasses.replace(
        ctx_factory(run=ByCommand(crontab=crontab, docker="desktop-linux")),
        which=lambda n: "/usr/bin/docker" if n == "docker" else None,
    )
    views = by_key(ctx)
    assert (views["runtime.active"].value, views["runtime.active"].source) == (
        "docker-desktop",
        "detected",
    )
    assert re.fullmatch(r"desktop-linux, answered in \d+ ms", views["runtime.active"].evidence)
    assert list(views)[:3] == ["ui.theme", "updates.enabled", "updates.time"]
    assert (views["ui.theme"].value, views["ui.theme"].source) == ("synthwave", "you")
    assert (views["updates.enabled"].value, views["updates.enabled"].source) == ("on", "detected")
    assert (views["updates.time"].value, views["updates.time"].source) == ("05:45", "detected")
    assert views["updates.time"].evidence
    assert (views["stack.ports"].value, views["stack.ports"].source) == (
        "6333,6334,8529,8100",
        "default",
    )
    assert (
        views["state.dir"].source == "detected"
        and "EMBEDDINGTON_HOME" in views["state.dir"].evidence
    )
    assert views["install.path"].changeable is False
    assert views["updates.enabled"].level == Level.PREVIEW_FIRST


def test_defaults_when_nothing_is_detected(ctx_factory):
    views = by_key(ctx_factory(run=ByCommand()))
    assert (views["ui.theme"].value, views["ui.theme"].source) == ("lane-oil", "default")
    assert (views["updates.enabled"].value, views["updates.enabled"].source) == ("off", "default")
    assert (views["updates.time"].value, views["updates.time"].source) == ("06:00", "default")
    assert views["stack.arango_memory_cap"].value.endswith("G")


def test_memory_cap_is_detected_from_the_consumer_env(ctx_factory):
    ctx = ctx_factory()
    env = ctx.repo_root / "consumer" / ".env"
    env.parent.mkdir(parents=True)
    env.write_text("ARANGO_MEMORY_CAP=3G\n")
    cap = by_key(ctx)["stack.arango_memory_cap"]
    assert (cap.value, cap.source) == ("3G", "detected")
    assert "consumer/.env" in cap.evidence


def test_set_theme_saves_and_round_trips(ctx_factory):
    ctx = ctx_factory()
    out = settings.set_value(ctx, "ui.theme", "synthwave")
    assert (out.route, out.proposal_id) == (Route.APPLY, None)
    text = (ctx.state_dir() / settings.SETTINGS_NAME).read_text()
    assert text.startswith("schema = 1\n") and '[ui]\ntheme = "synthwave"' in text
    assert tomllib.loads(text) == {"schema": 1, "ui": {"theme": "synthwave"}}
    assert settings.load(ctx) == {"ui.theme": "synthwave"}
    mode = (ctx.state_dir() / settings.SETTINGS_NAME).stat().st_mode & 0o777
    assert mode == 0o600


def test_updates_time_is_normalized(ctx_factory):
    ctx = ctx_factory()
    assert settings.set_value(ctx, "updates.time", "6:05").value == "06:05"


@pytest.mark.parametrize(
    "key,value",
    [
        ("updates.time", "25:00"),
        ("updates.time", "6pm"),
        ("ui.theme", "neon"),
        ("stack.arango_memory_cap", "lots"),
        ("stack.arango_memory_cap", "512M"),
        ("updates.enabled", "maybe"),
        ("no.such.key", "x"),
    ],
)
def test_set_rejects_bad_values_with_emb72(ctx_factory, key, value):
    ctx = ctx_factory()
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, key, value)
    assert exc.value.code == "EMB-72"
    assert not (ctx.state_dir() / settings.SETTINGS_NAME).exists()


def test_memory_cap_validation_normalizes():
    spec = settings.SETTINGS["stack.arango_memory_cap"]
    assert spec.validate("2g") == "2G"
    assert spec.validate("2048m") == "2048M"


def test_read_only_key_is_emb72(ctx_factory):
    ctx = ctx_factory()
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, "install.path", "/elsewhere")
    assert exc.value.code == "EMB-72" and "install.path is read-only here." in exc.value.friendly


class FakeKind(FakeChange):
    kind = "fake-kind"


@pytest.fixture
def fake_preview_setting(monkeypatch):
    change = FakeKind()
    monkeypatch.setitem(changes.REGISTRY, change.kind, change)
    spec = settings.SettingSpec(
        key="fake.cap",
        label="Fake cap",
        level=Level.PREVIEW_FIRST,
        changeable=True,
        default=lambda ctx: "1G",
        detect=lambda ctx: None,
        validate=lambda raw: raw,
        change_kind="fake-kind",
        help="a fake",
    )
    monkeypatch.setitem(settings.SETTINGS, spec.key, spec)
    return change


def test_preview_first_key_unattended_is_queued(ctx_factory, fake_preview_setting):
    ctx = ctx_factory(interactive=False)
    out = settings.set_value(ctx, "fake.cap", "2G")
    assert out.route == Route.QUEUE and out.proposal_id and out.proposal_id.startswith("fake-kind-")
    assert not (ctx.state_dir() / settings.SETTINGS_NAME).exists()
    assert fake_preview_setting.applied == []
    again = settings.set_value(ctx, "fake.cap", "2G")  # one entry per change, not per run
    assert again.proposal_id == out.proposal_id


def test_preview_first_under_yes_is_queued_even_on_a_terminal(ctx_factory, fake_preview_setting):
    ctx = ctx_factory(interactive=True, assume_yes=True)
    assert settings.set_value(ctx, "fake.cap", "2G").route == Route.QUEUE
    assert fake_preview_setting.applied == []


def test_preview_first_interactive_approves_inline_and_saves(ctx_factory, fake_preview_setting):
    ctx = ctx_factory(interactive=True, input_fn=lambda _p="": "y")
    out = settings.set_value(ctx, "fake.cap", "2G")
    assert out.route == Route.CONFIRM and out.proposal_id
    assert fake_preview_setting.applied == [{"value": "2G"}]
    assert settings.load(ctx) == {"fake.cap": "2G"}


def test_preview_first_interactive_no_leaves_it_waiting(ctx_factory, fake_preview_setting):
    ctx = ctx_factory(interactive=True, input_fn=lambda _p="": "n")
    out = settings.set_value(ctx, "fake.cap", "2G")
    assert out.route == Route.QUEUE and out.proposal_id
    assert fake_preview_setting.applied == []
    assert not (ctx.state_dir() / settings.SETTINGS_NAME).exists()


def test_just_do_it_runs_a_registered_applier_first(ctx_factory, monkeypatch):
    seen = []
    monkeypatch.setitem(settings.APPLIERS, "ui.theme", lambda ctx, value: seen.append(value))
    ctx = ctx_factory()
    settings.set_value(ctx, "ui.theme", "phosphor")
    assert seen == ["phosphor"]


def corrupt(ctx, body="[ui]\ntheme = \n"):
    path = ctx.state_dir() / settings.SETTINGS_NAME
    path.parent.mkdir(parents=True)
    path.write_text(body)
    return path


def test_corrupt_settings_fail_settings_verbs_but_not_status(ctx_factory, capsys):
    ctx = ctx_factory()
    path = corrupt(ctx)
    before = path.read_bytes()
    with pytest.raises(SetupError) as exc:
        settings.load(ctx)
    assert exc.value.code == "EMB-71"
    assert str(path) in exc.value.friendly and "line 2" in exc.value.friendly
    assert (
        verbs.settings_verb(Namespace(settings_action=None, json=False), ctx) == jsonout.EXIT_FAILED
    )
    assert "EMB-71" in ctx.console.file.getvalue()
    args = Namespace(settings_action="set", key="ui.theme", value="phosphor", json=True)
    assert verbs.settings_verb(args, ctx) == jsonout.EXIT_FAILED
    capsys.readouterr()
    rec = Recorder(state=ALL_GOOD)
    out = Console(file=io.StringIO(), width=100)
    assert command.main(["status", "--json"], console=out, deps=make_deps(rec)) == 0
    assert json.loads(capsys.readouterr().out)["schema"] == 1
    values, warning = settings.load_or_defaults(ctx)
    assert values == {} and warning and str(path) in warning
    assert path.read_bytes() == before


def test_load_or_defaults_never_raises(ctx_factory):
    ctx = ctx_factory()
    path = corrupt(ctx)
    path.write_bytes(b"\xff\xfe not utf8")
    assert settings.load_or_defaults(ctx)[0] == {}
    path.unlink()
    path.mkdir()  # a directory where the file should be: unreadable
    assert settings.load_or_defaults(ctx)[0] == {}
    assert (
        settings.load_or_defaults(ctx_factory(env={"EMBEDDINGTON_HOME": "/nonexistent/x"}))[0] == {}
    )


def test_unknown_keys_survive_a_save(ctx_factory):
    ctx = ctx_factory()
    corrupt(
        ctx, 'schema = 1\n[future]\nname = "x"\ncount = 3\non = true\n[ui]\ntheme = "pastel-pop"\n'
    )
    settings.set_value(ctx, "updates.time", "07:15")
    assert tomllib.loads((ctx.state_dir() / settings.SETTINGS_NAME).read_text()) == {
        "schema": 1,
        "future": {"name": "x", "count": 3, "on": True},
        "ui": {"theme": "pastel-pop"},
        "updates": {"time": "07:15"},
    }


def test_save_refuses_values_it_cannot_write(ctx_factory):
    ctx = ctx_factory()
    corrupt(ctx, "[future]\nitems = [1, 2]\n")
    with pytest.raises(SetupError) as exc:
        settings.set_value(ctx, "ui.theme", "phosphor")
    assert exc.value.code == "EMB-71"


def test_writer_escapes_strings(ctx_factory):
    ctx = ctx_factory()
    settings.save(ctx, {"x.note": 'a "quoted" \\ line\nnext'})
    assert settings.load(ctx) == {"x.note": 'a "quoted" \\ line\nnext'}


def test_settings_file_never_holds_a_secret(ctx_factory):
    ctx = ctx_factory()
    env = ctx.repo_root / "consumer" / ".env"
    env.parent.mkdir(parents=True)
    env.write_text("ARANGO_ROOT_PASSWORD=CANARYPASS\nARANGO_MEMORY_CAP=2G\n")
    for key, value in (("ui.theme", "synthwave"), ("updates.time", "08:00")):
        settings.set_value(ctx, key, value)
        text = (ctx.state_dir() / settings.SETTINGS_NAME).read_text()
        assert "CANARYPASS" not in text
    shown = json.dumps([v.__dict__ for v in settings.view(ctx)], default=str)
    assert "CANARYPASS" not in shown


def test_settings_json_shape(ctx_factory, capsys):
    ctx = ctx_factory(run=ByCommand())
    assert verbs.settings_verb(Namespace(settings_action=None, json=True), ctx) == jsonout.EXIT_OK
    doc = json.loads(capsys.readouterr().out)
    assert doc["schema"] == 1 and doc["kind"] == "settings"
    first = doc["settings"][0]
    assert set(first) == {
        "key",
        "label",
        "value",
        "source",
        "evidence",
        "level",
        "changeable",
        "help",
    }
    assert first["key"] == "ui.theme" and first["level"] == "just-do-it"
    assert [s["key"] for s in doc["settings"]] == list(settings.SETTINGS)


def test_settings_set_verb(ctx_factory, capsys):
    ctx = ctx_factory()
    args = Namespace(settings_action="set", key="ui.theme", value="high-contrast", json=True)
    assert verbs.settings_verb(args, ctx) == jsonout.EXIT_OK
    doc = json.loads(capsys.readouterr().out)
    assert (doc["kind"], doc["key"], doc["value"], doc["route"]) == (
        "settings-set",
        "ui.theme",
        "high-contrast",
        "apply",
    )
    bad = Namespace(settings_action="set", key="ui.theme", value="neon", json=False)
    assert verbs.settings_verb(bad, ctx) == jsonout.EXIT_FAILED
    assert "EMB-72" in ctx.console.file.getvalue()


def test_settings_set_verb_waiting_exits_3(ctx_factory, fake_preview_setting, capsys):
    ctx = ctx_factory()
    args = Namespace(settings_action="set", key="fake.cap", value="2G", json=False)
    assert verbs.settings_verb(args, ctx) == jsonout.EXIT_WAITING
    assert "embeddington approve fake-kind-" in ctx.console.file.getvalue()


def test_command_line_parses_the_settings_verbs():
    parser = command._build_parser()
    a = parser.parse_args(["settings", "--json"])
    assert (a.command, a.settings_action, a.json) == ("settings", None, True)
    b = parser.parse_args(["settings", "set", "ui.theme", "phosphor", "--json", "--yes"])
    assert (b.settings_action, b.key, b.value, b.json, b.yes) == (
        "set",
        "ui.theme",
        "phosphor",
        True,
        True,
    )
    c = parser.parse_args(["settings", "--json", "set", "ui.theme", "phosphor"])
    assert c.json is True
    d = parser.parse_args(["settings", "set", "ui.theme", "phosphor"])
    assert d.json is False and d.yes is False


def test_a_commented_out_line_reads_as_updates_off(ctx_factory):
    commented = "# 0 6 * * * cd /x && .venv/bin/embeddington-setup --yes\n"
    views = by_key(ctx_factory(run=ByCommand(crontab=commented)))
    assert views["updates.enabled"].value == "off"
    assert views["updates.time"].value == "06:00"
    assert views["updates.time"].source == "default"


# --- a Mac's launchd agent ------------------------------------------------------------------

NIGHTLY_LINE = "45 5 * * * cd /x && .venv/bin/embeddington-setup --yes\n"


def test_a_launchd_agent_reads_as_updates_on(ctx_factory):
    ctx = ctx_factory(platform="darwin", run=ByCommand(crontab=NIGHTLY_LINE))
    write_agent(ctx.home, StartCalendarInterval={"Hour": 7, "Minute": 30})
    views = by_key(ctx)
    enabled, time = views["updates.enabled"], views["updates.time"]
    assert (enabled.value, enabled.evidence) == ("on", "a launchd agent runs it")
    assert (time.value, time.evidence) == ("07:30", "read from the launchd agent")
    assert settings.schedule_install_params(ctx) == {"time": "07:30"}


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_a_crontab_line_keeps_todays_words(ctx_factory, platform):
    views = by_key(ctx_factory(platform=platform, run=ByCommand(crontab=NIGHTLY_LINE)))
    assert views["updates.enabled"].evidence == "an embeddington line is in your crontab"
    assert views["updates.time"].evidence == "read from your crontab"


def test_linux_does_not_see_an_agent(ctx_factory):
    ctx = ctx_factory(run=ByCommand())
    write_agent(ctx.home)
    assert by_key(ctx)["updates.enabled"].value == "off"


@pytest.mark.parametrize(
    "platform, note",
    [
        ("darwin", "settings.toml says on, but this Mac has no nightly update"),
        ("linux", "settings.toml says on, but your crontab has no embeddington line"),
    ],
)
def test_a_saved_on_without_a_schedule_is_out_of_date(ctx_factory, platform, note):
    ctx = ctx_factory(platform=platform, run=ByCommand())
    settings.remember(ctx, "updates.enabled", "on")
    view = by_key(ctx)["updates.enabled"]
    assert (view.value, view.evidence) == ("off", note)


@pytest.mark.parametrize("as_json", [True, False], ids=["json", "text"])
def test_a_new_update_time_says_that_an_unseen_crontab_line_may_run(ctx_factory, capsys, as_json):
    run = FakeRun([RunResult(1, "", "crontab: permission denied")] * 20)
    ctx = ctx_factory(
        platform="darwin",
        run=lambda cmd, **kw: run(cmd, **kw) if cmd[0] == "crontab" else RunResult(0, "", ""),
    )
    write_agent(ctx.home)
    args = Namespace(settings_action="set", key="updates.time", value="07:45", json=as_json)
    assert verbs.settings_verb(args, ctx) == jsonout.EXIT_OK
    said = ctx.console.file.getvalue()
    if as_json:
        said = json.loads(capsys.readouterr().out)["note"]
    assert "an embeddington line in it may still run" in " ".join(said.split())
