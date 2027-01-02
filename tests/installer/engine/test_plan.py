"""The install plan: findings, recommended-first questions, and actions; read-only."""

import dataclasses
import json
from pathlib import Path

import pytest

from consumer import state_paths
from installer.docker_probe import Runtime
from installer.engine import appliers, plan
from installer.engine.levels import Level
from installer.engine.paths import PathCheck
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import write_agent
from tests.installer.test_windows_side import small_drive
from tests.installer.test_windows_task import ENV

UBUNTU = 'ID=ubuntu\nID_LIKE=debian\nVERSION_ID="24.04"\n'


def rt(name="orbstack", *, answering=True, ms=40, supported=True, refuses=False):
    return Runtime(
        name, "/bin/docker", name, True, answering, ms if answering else None,
        "27.1.1" if answering else None, "2.29.0", supported, "", refuses,
    )  # fmt: skip


def make(ctx_factory, *, platform="linux", have=(), exists=(), env=None, run=None):
    """A ctx where `which` finds `have` and `exists` finds `exists` (strings or Paths)."""
    ctx = ctx_factory(platform=platform, env=env, run=run)
    found = {str(p) for p in exists}
    return dataclasses.replace(
        ctx,
        which=lambda n: f"/usr/bin/{n}" if n in have else None,
        exists=lambda p: str(p) in found,
    )


def finished(tmp_path):
    """What a finished install leaves: its settings, and the cursor of the data it loaded."""
    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    cursor = state_paths.default_cursor_path(env, tmp_path / "home")
    return [tmp_path / "repo" / "consumer" / ".env", cursor]


def q(doc, qid):
    return next((x for x in doc["questions"] if x["id"] == qid), None)


def ids(doc):
    return [x["id"] for x in doc["questions"]]


@pytest.fixture(autouse=True)
def _distro(monkeypatch):
    monkeypatch.setattr(appliers, "_read_os_release", lambda: UBUNTU)


def test_plan_recommended_option_is_first_with_reason_and_evidence(ctx_factory):
    ctx = make(ctx_factory, platform="darwin", have=("brew",))
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt("orbstack", ms=40)])
    assert doc["schema"] == 1 and doc["kind"] == "install-plan"
    for question in doc["questions"]:
        flags = [o["recommended"] for o in question["options"]]
        assert flags[0] is True and flags.count(True) == 1, question["id"]
        assert question["default"] == question["options"][0]["value"]
        assert all(o["reason"] for o in question["options"])
    runtime = q(doc, "runtime")
    first = runtime["options"][0]
    assert first["value"] == "use"
    assert first["reason"] == "it's running and answered in 40 ms"
    assert first["evidence"]["answered_in"] == "40 ms"
    assert first["evidence"]["runtime"] == "orbstack"


def test_the_runtime_question_uses_the_names_people_know(ctx_factory):
    def label(name, **kw):
        found = dataclasses.replace(rt(**kw), name=name)
        doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[found])
        return next(o["label"] for o in q(doc, "runtime")["options"] if o["value"] == "use")

    assert label("docker-desktop") == "Use Docker Desktop"
    assert label("colima", answering=False) == "Use Colima (start it first)"
    assert label("unknown") == "Use docker"  # the docker command answers; its app has no name


def test_plan_without_an_answering_runtime_recommends_the_install(ctx_factory):
    ctx = make(ctx_factory, platform="darwin", have=("brew",))
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[])
    values = [o["value"] for o in q(doc, "runtime")["options"]]
    assert values == ["install:orbstack", "install:colima", "other"]
    assert q(doc, "runtime")["default"] == "install:orbstack"


@pytest.mark.parametrize(
    ("platform", "name", "values"),
    [
        ("darwin", "orbstack", ["use", "install:colima", "other"]),
        ("darwin", "colima", ["use", "install:orbstack", "other"]),
        ("darwin", "docker-desktop", ["use", "install:orbstack", "install:colima", "other"]),
        ("linux", "docker-engine", ["use", "other"]),
        ("wsl2", "docker-engine", ["use", "other"]),
        ("linux", "docker-desktop", ["use", "install:docker-engine", "other"]),
    ],
)
@pytest.mark.parametrize("answering", [True, False], ids=["on", "off"])
def test_a_runtime_that_is_there_comes_before_a_new_one(
    ctx_factory, platform, name, values, answering
):
    """Closed isn't gone: whoever has Docker Desktop doesn't need OrbStack beside it."""
    ctx = make(ctx_factory, platform=platform, have=("brew",) if platform == "darwin" else ())
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt(name, answering=answering)])
    question = q(doc, "runtime")
    assert question["default"] == "use"
    assert [o["value"] for o in question["options"]] == values
    assert [o["value"] for o in question["options"] if o["recommended"]] == ["use"]
    assert not [a for a in doc["actions"] if a["id"].startswith("runtime:")]


def test_a_closed_runtime_is_to_be_started_before_the_install(ctx_factory):
    doc = plan.build_install_plan(
        make(ctx_factory), launcher=False, runtimes=[rt("docker-engine", answering=False)]
    )
    use = q(doc, "runtime")["options"][0]
    assert use["label"] == "Use Docker Engine (start it first)"
    assert use["reason"] == "it's installed, but it isn't running: start it before you go on"


def test_a_docker_that_refuses_this_user_is_not_called_closed(ctx_factory):
    found = rt("docker-engine", answering=False, refuses=True)
    doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[found])
    use = q(doc, "runtime")["options"][0]
    assert (use["value"], use["recommended"]) == ("use", True)
    assert use["label"] == "Use Docker Engine (it runs, but refuses your user)"
    assert use["reason"] == (
        "it's installed and running, but your user may not use it yet: the install says how to "
        "fix that"
    )


def test_a_docker_command_without_a_known_runtime_is_not_one_to_start(ctx_factory):
    """Homebrew's `docker` alone, say: nobody can start that, so an install is still offered."""
    ctx = make(ctx_factory, platform="darwin", have=("brew",))
    stray = rt("unknown", answering=False)
    question = q(plan.build_install_plan(ctx, launcher=False, runtimes=[stray]), "runtime")
    assert question["default"] == "install:orbstack"
    assert "use" in [o["value"] for o in question["options"]]
    closed = rt("docker-desktop", answering=False)
    question = q(plan.build_install_plan(ctx, launcher=False, runtimes=[stray, closed]), "runtime")
    assert question["options"][0]["label"] == "Use Docker Desktop (start it first)"


@pytest.mark.parametrize("answering", [True, False], ids=["on", "off"])
def test_an_answer_to_install_what_is_there_now_means_using_it(ctx_factory, answering):
    """The answers file is from before the install that the person approved."""
    ctx = make(ctx_factory, platform="darwin", have=("brew",))
    there = [rt("orbstack", answering=answering)]
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=there)
    parsed = plan.parse_answers(doc, ["runtime=install:orbstack"])
    assert parsed["runtime"] == "use" and "runtime" in parsed.given
    other = plan.parse_answers(doc, ["runtime=install:colima"])
    assert other["runtime"] == "install:colima"
    with pytest.raises(SetupError) as caught:
        plan.parse_answers(doc, ["runtime=install:docker-engine"])  # not here, and not on a Mac
    assert caught.value.code == "EMB-73"


def test_plan_colima_is_never_recommended_and_explains_the_manual_steps(ctx_factory):
    ctx = make(ctx_factory, platform="darwin", have=("brew",))
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt(answering=False)])
    colima = next(o for o in q(doc, "runtime")["options"] if o["value"] == "install:colima")
    assert colima["recommended"] is False
    assert "three short manual steps" in colima["reason"]
    assert q(doc, "runtime")["default"] != "install:colima"


def test_plan_colima_action_is_preview_first_and_shows_steps_not_runs_them(ctx_factory):
    ctx = make(ctx_factory, platform="darwin", have=("brew",))
    actions = plan.actions_for_answers(ctx, {"runtime": "install:colima"}, launcher=False)
    (action,) = [a for a in actions if a["id"] == "runtime:colima"]
    assert action["level"] == str(Level.PREVIEW_FIRST)
    assert "shows you the steps" in action["label"] and "doesn't run them" in action["label"]


def test_plan_docker_engine_offered_on_a_known_linux_distro_only(ctx_factory, monkeypatch):
    doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[])
    assert [o["value"] for o in q(doc, "runtime")["options"]] == ["install:docker-engine", "other"]
    monkeypatch.setattr(appliers, "_read_os_release", lambda: "ID=plan9\n")
    doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[])
    assert [o["value"] for o in q(doc, "runtime")["options"]] == ["other"]
    assert q(doc, "runtime")["default"] == "other"


def test_plan_runtime_actions_follow_the_default_answers(ctx_factory):
    ctx = make(ctx_factory, platform="darwin", have=("brew",))
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[])
    by_id = {a["id"]: a for a in doc["actions"]}
    assert by_id["runtime:orbstack"]["level"] == str(Level.PREVIEW_FIRST)
    assert by_id["runtime:orbstack"]["label"] == "Install OrbStack"
    assert "runtime:colima" not in by_id
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert not [a for a in doc["actions"] if a["id"].startswith("runtime:")]


def test_plan_for_existing_install_asks_mode_update_first(ctx_factory, tmp_path):
    ctx = make(ctx_factory, exists=finished(tmp_path))
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert ids(doc)[0] == "mode"
    first = q(doc, "mode")["options"][0]
    assert first["value"] == "update" and first["recommended"]
    assert "keeps your data" in first["reason"] and "newest graph" in first["reason"]
    assert [o["value"] for o in q(doc, "mode")["options"]] == ["update", "repair"]
    repair = q(doc, "mode")["options"][1]["reason"]  # both bring newer data, so both say it
    assert "re-checks every part, fixes what is broken" in repair
    assert "brings your data up to date, as in an update" in repair
    fresh = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[rt()])
    assert q(fresh, "mode") is None


def test_launcher_plan_asks_install_dir(ctx_factory):
    ctx = make(ctx_factory)
    doc = plan.build_install_plan(ctx, launcher=True, runtimes=[rt()])
    question = q(doc, "install_dir")
    first = question["options"][0]
    assert first["value"] == "~/embeddington" and first["recommended"]
    assert set(first["evidence"]) >= {"disk", "writable", "empty"}
    assert any(a["id"] == "clone" for a in doc["actions"])
    assert q(plan.build_install_plan(ctx, launcher=False, runtimes=[rt()]), "install_dir") is None


def test_launcher_plan_skips_install_dir_when_an_install_exists(ctx_factory, tmp_path):
    ctx = make(ctx_factory, exists=finished(tmp_path))
    doc = plan.build_install_plan(ctx, launcher=True, runtimes=[rt()])
    assert q(doc, "install_dir") is None and q(doc, "mode") is not None


@pytest.mark.parametrize("launcher", [False, True])
def test_an_install_that_stopped_partway_is_asked_like_a_new_one(ctx_factory, tmp_path, launcher):
    """Its settings are written and no data is loaded: there is nothing to update (EMB-34),
    and its folder is already chosen."""
    ctx = make(ctx_factory, exists=finished(tmp_path)[:1])
    doc = plan.build_install_plan(ctx, launcher=launcher, runtimes=[rt()])
    assert q(doc, "mode") is None and q(doc, "install_dir") is None
    assert q(doc, "releases") is not None
    assert "install" in [a["id"] for a in doc["actions"]]


def test_launcher_plan_for_a_refused_folder_recommends_the_subfolder(ctx_factory, tmp_path):
    busy = tmp_path / "busy"
    busy.mkdir()
    (busy / "photo.jpg").write_text("x")
    doc = plan.build_install_plan(
        make(ctx_factory), launcher=True, install_dir=busy, runtimes=[rt()]
    )
    options = q(doc, "install_dir")["options"]
    assert options[0]["value"] == str(busy / "embeddington") and options[0]["recommended"]
    assert options[1]["value"] == str(busy) and not options[1]["recommended"]
    assert options[1]["evidence"]["empty"].startswith("refuse")


def test_the_plan_takes_the_suggested_folder_from_the_check_not_its_words(
    ctx_factory, tmp_path, monkeypatch
):
    def check(folder, **_):
        if Path(folder) == tmp_path / "busy":
            suggestion = str(tmp_path / "elsewhere")
            return [PathCheck("empty", "refuse", "No folder is named here.", suggestion)]
        return [PathCheck("empty", "ok", "The folder is empty.")]

    monkeypatch.setattr(plan.paths, "check_install_dir", check)
    doc = plan.build_install_plan(
        make(ctx_factory), launcher=True, install_dir=tmp_path / "busy", runtimes=[rt()]
    )
    values = [o["value"] for o in q(doc, "install_dir")["options"]]
    assert values == [str(tmp_path / "elsewhere"), str(tmp_path / "busy")]


def test_launcher_plan_offers_no_folder_inside_a_file(ctx_factory, tmp_path):
    (tmp_path / "notes.txt").write_text("x")
    doc = plan.build_install_plan(
        make(ctx_factory), launcher=True, install_dir=tmp_path / "notes.txt", runtimes=[rt()]
    )
    (only,) = q(doc, "install_dir")["options"]
    assert only["value"] == str(tmp_path / "notes.txt")
    assert only["evidence"]["empty"] == f"refuse: {only['reason']}" and "file" in only["reason"]


def test_plan_optional_questions_appear_only_when_they_apply(ctx_factory):
    bare = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[rt()])
    assert "claude_code" not in ids(bare) and "claude_desktop" not in ids(bare)
    ctx = make(
        ctx_factory, platform="darwin", have=("claude",), exists=[Path("/Applications/Claude.app")]
    )
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert [o["value"] for o in q(doc, "claude_code")["options"]] == ["yes", "no"]
    assert [o["value"] for o in q(doc, "claude_desktop")["options"]] == [
        "extension",
        "config",
        "no",
    ]
    linux = make(ctx_factory, have=("claude",), exists=[Path("/Applications/Claude.app")])
    assert "claude_desktop" not in ids(plan.build_install_plan(linux, launcher=False, runtimes=[]))


@pytest.mark.parametrize("platform, asked", [("wsl2", False), ("linux", True)])
def test_a_claude_of_windows_is_not_asked_about_as_one_inside(ctx_factory, platform, asked):
    ctx = make(ctx_factory, platform=platform)
    ctx = dataclasses.replace(ctx, which=lambda _name: "/mnt/c/npm/claude")
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert ("claude_code" in ids(doc)) is asked


def test_plan_path_entry_asks_only_when_local_bin_is_missing_from_path(ctx_factory):
    doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[rt()])
    assert [o["value"] for o in q(doc, "path_entry")["options"]] == ["yes", "no"]
    on_path = make(ctx_factory, env={"PATH": f"/usr/bin:{ctx_factory().home}/.local/bin"})
    assert "path_entry" not in ids(plan.build_install_plan(on_path, launcher=False, runtimes=[]))
    fish = make(ctx_factory, env={"SHELL": "/usr/bin/fish"})
    assert "path_entry" not in ids(plan.build_install_plan(fish, launcher=False, runtimes=[]))


def test_plan_updates_questions_default_on_at_six(ctx_factory):
    doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[rt()])
    assert [o["value"] for o in q(doc, "updates")["options"]] == ["on", "off"]
    assert q(doc, "updates_time")["default"] == "06:00"
    by_id = {a["id"]: a for a in doc["actions"]}
    assert by_id["schedule"]["level"] == str(Level.PREVIEW_FIRST)
    assert by_id["path-entry"]["level"] == str(Level.PREVIEW_FIRST)


def test_plan_actions_levels_are_known(ctx_factory):
    ctx = make(ctx_factory, platform="darwin", have=("brew", "claude"))
    doc = plan.build_install_plan(ctx, launcher=True, runtimes=[])
    assert doc["actions"]
    for action in doc["actions"]:
        assert set(action) == {"id", "label", "level"}
        assert action["level"] in {str(lv) for lv in Level}


def test_plan_is_read_only(ctx_factory, tmp_path):
    """Nothing under home or the state dir changes, and no write command runs."""

    def snapshot():
        return sorted(
            (str(p.relative_to(tmp_path)), p.stat().st_mtime_ns, p.stat().st_size)
            for p in tmp_path.rglob("*")
        )

    ctx = make(ctx_factory, platform="darwin", have=("brew", "claude", "git"))
    before = snapshot()
    plan.build_install_plan(ctx, launcher=True, runtimes=[rt(answering=False)])
    plan.build_install_plan(ctx, launcher=False)
    assert snapshot() == before
    assert not ctx.state_dir().exists()
    writers = {"brew", "apt-get", "apt", "dnf", "sudo", "mkdir", "tee", "rm"}
    for call in ctx.run.calls:
        assert Path(call["cmd"][0]).name not in writers, call["cmd"]
        assert call["cmd"][:2] != ["git", "clone"]
        if Path(call["cmd"][0]).name == "crontab":
            assert call["cmd"] == ["crontab", "-l"]  # a read; any other form writes


def test_plan_never_contains_env_values(ctx_factory, tmp_path):
    env_file = tmp_path / "repo" / "consumer" / ".env"
    env_file.parent.mkdir(parents=True)
    env_file.write_text("ARANGO_PASSWORD=CANARY-secret-value\n")
    ctx = make(ctx_factory, exists=finished(tmp_path), env={"EMBEDDINGTON_API_TOKEN": "CANARY-env"})
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    text = json.dumps(doc)
    assert "CANARY" not in text


def test_plan_notes_mention_the_uv_download_for_the_launcher(ctx_factory):
    ctx = make(ctx_factory)
    notes = plan.build_install_plan(ctx, launcher=True, runtimes=[rt()])["notes"]
    assert any("uv" in n and ".cache/embeddington" in n for n in notes)
    assert plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])["notes"] == []


def test_plan_findings_are_included_and_json_ready(ctx_factory):
    doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[rt()])
    keys = [f["key"] for f in doc["findings"]]
    assert keys[0] == "os" and "existing_install" in keys
    json.dumps(doc)


CRON_ON = "15 7 * * * /home/pat/embeddington/.venv/bin/embeddington-setup --update --yes\n"


def _existing(ctx_factory, tmp_path, crontab, platform="linux"):
    from installer.runner import RunResult

    class Cron:
        def __init__(self):
            self.calls = []

        def __call__(self, cmd, **kw):
            self.calls.append({"cmd": list(cmd)})
            if cmd[:2] == ["crontab", "-l"]:
                return RunResult(0, crontab, "")
            return RunResult(1, "", "")

    return make(ctx_factory, platform=platform, exists=finished(tmp_path), run=Cron())


def test_existing_install_with_updates_off_defaults_off_and_queues_nothing(ctx_factory, tmp_path):
    ctx = _existing(ctx_factory, tmp_path, "")
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    updates = q(doc, "updates")
    assert updates["default"] == "off"
    assert updates["options"][0]["value"] == "on" and updates["options"][0]["recommended"]
    assert "source" in next(o for o in updates["options"] if o["value"] == "off")["evidence"]
    assert "schedule" not in {a["id"] for a in doc["actions"]}


def test_existing_install_uses_the_installed_time(ctx_factory, tmp_path):
    ctx = _existing(ctx_factory, tmp_path, CRON_ON)
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert q(doc, "updates")["default"] == "on"
    time_q = q(doc, "updates_time")
    assert time_q["default"] == "07:15"
    assert time_q["options"][0]["evidence"]["source"] == "your crontab, 07:15"
    schedule = next(a for a in doc["actions"] if a["id"] == "schedule")
    assert "07:15" in schedule["label"]


def _sources(doc):
    """What the updates and time questions say their defaults came from."""
    updates, time_q = q(doc, "updates"), q(doc, "updates_time")
    pick = next(o for o in updates["options"] if o["value"] == updates["default"])
    return (
        updates["default"],
        pick["evidence"]["source"],
        time_q["options"][0]["evidence"]["source"],
    )


@pytest.mark.parametrize(
    "when, sources",
    [
        ({"Hour": 7, "Minute": 30}, ("on", "a launchd agent, 07:30", "a launchd agent, 07:30")),
        ({"Hour": 7}, ("on", "a launchd agent", "the usual time")),
    ],
)
def test_existing_mac_install_with_an_agent(ctx_factory, tmp_path, when, sources):
    ctx = _existing(ctx_factory, tmp_path, CRON_ON, platform="darwin")
    write_agent(ctx.home, StartCalendarInterval=when)
    assert _sources(plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])) == sources


@pytest.mark.parametrize(
    "platform, crontab, sources",
    [
        ("darwin", CRON_ON, ("on", "your crontab, 07:15", "your crontab, 07:15")),
        ("darwin", "", ("off", "this Mac has no nightly update", "the usual time")),
        ("linux", "", ("off", "your crontab has no embeddington line", "the usual time")),
    ],
)
def test_existing_install_without_an_agent(ctx_factory, tmp_path, platform, crontab, sources):
    ctx = _existing(ctx_factory, tmp_path, crontab, platform=platform)
    assert _sources(plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])) == sources


def test_fresh_install_still_defaults_updates_on_at_six(ctx_factory):
    doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[rt()])
    assert q(doc, "updates")["default"] == "on"
    assert q(doc, "updates_time")["default"] == "06:00"
    assert not any(c["cmd"][:1] == ["crontab"] for c in make(ctx_factory).run.calls)


# --- the releases question (issue 179): fresh installs only, every release by default ---

RELEASES_JSON = json.dumps(
    {
        "schema_version": "1.0",
        "current": "brazil",
        "releases": [
            {
                "name": "brazil",
                "label": "Brazil",
                "status": "current",
                "feed_tag": "feed-brazil",
                "baseline_size_bytes": 628_000_000,
                "disk_estimate_bytes": 2_500_000_000,
            },
            {
                "name": "australia",
                "label": "Australia",
                "status": "frozen",
                "frozen_on": "2026-12-05",
                "feed_tag": "feed-australia",
                "baseline_size_bytes": 609_000_000,
                "disk_estimate_bytes": 2_400_000_000,
            },
            {
                "name": "zurich",
                "label": "Zurich",
                "status": "frozen",
                "frozen_on": "2026-09-27",
                "feed_tag": "feed-zurich",
                "baseline_size_bytes": 498_000_000,
                "disk_estimate_bytes": 2_000_000_000,
            },
        ],
    }
)


def with_index(ctx_factory, body=RELEASES_JSON, **kw):
    """A ctx whose http_get serves the release index (and nothing else)."""
    from tests.installer.conftest import FakeHttp

    ctx = make(ctx_factory, **kw)
    return dataclasses.replace(ctx, http_get=FakeHttp({"releases/releases.json": (200, body)}))


def test_a_fresh_install_plan_asks_which_releases_listing_each_with_its_sizes(ctx_factory):
    doc = plan.build_install_plan(with_index(ctx_factory), launcher=False, runtimes=[rt()])
    question = q(doc, "releases")
    assert question["default"] == "all"
    values = [o["value"] for o in question["options"]]
    assert values == ["all", "brazil", "australia", "zurich"]
    first = question["options"][0]
    assert first["recommended"] and first["label"] == (
        "All three: 1.7 GB download, about 6.9 GB on disk"
    )
    prompt = question["prompt"]
    for words in (
        "Brazil (current, 628 MB download, about 2.5 GB on disk)",
        "Australia (frozen since 2026-12-05, 609 MB download, about 2.4 GB on disk)",
        "Zurich (frozen since 2026-09-27, 498 MB download, about 2.0 GB on disk)",
    ):
        assert words in prompt
    assert all(o["reason"] for o in question["options"])


def test_an_existing_install_is_not_asked_about_releases(ctx_factory, tmp_path):
    ctx = with_index(ctx_factory, exists=finished(tmp_path))
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert q(doc, "releases") is None


def test_without_the_release_list_the_plan_offers_every_release(ctx_factory):
    doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[rt()])
    question = q(doc, "releases")
    assert [o["value"] for o in question["options"]] == ["all"]
    assert "couldn't be read" in question["options"][0]["reason"]


def test_a_damaged_release_list_is_the_same_as_none(ctx_factory):
    ctx = with_index(ctx_factory, body='{"releases": "nope"}')
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert [o["value"] for o in q(doc, "releases")["options"]] == ["all"]


def test_the_releases_answer_takes_one_name_a_list_or_all(ctx_factory):
    doc = plan.build_install_plan(with_index(ctx_factory), launcher=False, runtimes=[rt()])
    assert plan.parse_answers(doc)["releases"] == "all"
    assert plan.parse_answers(doc, ["releases=australia"])["releases"] == "australia"
    both = plan.parse_answers(doc, ["releases=australia, brazil,australia"])
    assert both["releases"] == "australia,brazil"
    for bad in ("mars", "australia,mars", "all,brazil", ""):
        with pytest.raises(plan.SetupError) as info:
            plan.parse_answers(doc, [f"releases={bad}"])
        assert info.value.code == "EMB-73", bad


def test_the_releases_answer_reaches_the_import(ctx_factory):
    ctx = with_index(ctx_factory)
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    answers = plan.parse_answers(doc, ["releases=australia"])
    seen = {}

    def run_import(*_a, **kw):
        seen.update(kw)

    job = plan._Job(ctx, answers.given)
    inner = plan._for_this_run(
        ctx, doc, answers, {"run_import": run_import, "claude_wiring": None}, None, job
    )
    inner["run_import"]("console", "root", "pw", repo="r", force_baseline=False)
    assert seen["releases"] == "australia" and seen["repo"] == "r"


def test_the_plan_reads_the_release_list_with_only_rich_installed():
    """The launcher plans before the clone has its packages: the reader is stdlib only."""
    from tests.installer.engine.test_plan_imports import _run

    res = _run(
        "import installer.release_choice as rc\n"
        "rows = rc.parse_offered('''" + RELEASES_JSON + "''')\n"
        "assert [r.name for r in rows] == ['brazil', 'australia', 'zurich']\n"
        "assert 'embeddington' not in sys.modules\n"
    )
    assert res.returncode == 0, res.stderr


def test_a_releases_answer_still_counts_when_a_stopped_first_try_made_the_install_existing(
    ctx_factory, tmp_path
):
    """Its first add makes it read as existing, but it may still have releases to add."""
    doc = plan.build_install_plan(
        with_index(ctx_factory, exists=finished(tmp_path)), launcher=False, runtimes=[rt()]
    )
    assert q(doc, "releases") is None
    assert plan.parse_answers(doc, ["releases=australia"])["releases"] == "australia"
    assert plan.parse_answers(doc, ["releases=a,,b"])["releases"] == "a,b"
    for bad in ("", "Mars!", "all,a"):
        with pytest.raises(plan.SetupError):
            plan.parse_answers(doc, [f"releases={bad}"])


def test_a_release_list_that_breaks_off_mid_answer_offers_every_release(ctx_factory):
    """R87: an HTTP protocol error reading the index is the same as no index."""
    import http.client

    ctx = make(ctx_factory)
    answer = ctx.http_get

    def broken(url, timeout=None):
        if url.endswith("releases/releases.json"):
            raise http.client.BadStatusLine("garbage")
        return answer(url, timeout=timeout)

    ctx = dataclasses.replace(ctx, http_get=broken)
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert [o["value"] for o in q(doc, "releases")["options"]] == ["all"]


@pytest.mark.parametrize("there", [True, False])
def test_the_path_isnt_asked_about_when_the_profile_has_the_line(ctx_factory, there):
    """In the terminal that was open before, the folder isn't on the PATH yet."""
    from installer import path_shim

    ctx = make(ctx_factory)
    shell = Path(ctx.env["SHELL"]).name
    if there:
        path_shim.add_profile_block(path_shim.profile_path(shell, ctx.home, ctx.platform))
    asked = ids(plan.build_install_plan(ctx, launcher=False, runtimes=[rt()]))
    assert ("path_entry" in asked) is not there


def test_the_install_dir_question_counts_the_windows_drive(ctx_factory, monkeypatch):
    """#215. The findings of the same plan have asked Windows already, so it isn't asked again."""
    played = small_drive(monkeypatch)

    def run(cmd, **how):
        windows = cmd[0].endswith("powershell.exe")
        return played(cmd, **how) if windows else RunResult(127, "", "")

    ctx = ctx_factory(run=run, platform="wsl2", env=ENV)
    doc = plan.build_install_plan(ctx, launcher=True, runtimes=[rt()])
    evidence = q(doc, "install_dir")["options"][0]["evidence"]["disk"]
    assert evidence.startswith("refuse: Only 2 GB free on the Windows drive")
    asked = [script for script in played.scripts if "AvailableFreeSpace" in script]
    assert len(asked) == 1
