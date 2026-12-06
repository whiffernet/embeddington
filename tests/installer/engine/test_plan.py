"""The install plan: findings, recommended-first questions, and actions; read-only."""

import dataclasses
import json
from pathlib import Path

import pytest

from installer.docker_probe import Runtime
from installer.engine import appliers, plan
from installer.engine.levels import Level

UBUNTU = 'ID=ubuntu\nID_LIKE=debian\nVERSION_ID="24.04"\n'


def rt(name="orbstack", *, answering=True, ms=40, supported=True):
    return Runtime(
        name, "/bin/docker", name, True, answering, ms if answering else None,
        "27.1.1" if answering else None, "2.29.0", supported, "",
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


def test_plan_without_an_answering_runtime_recommends_the_install(ctx_factory):
    ctx = make(ctx_factory, platform="darwin", have=("brew",))
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[])
    values = [o["value"] for o in q(doc, "runtime")["options"]]
    assert values == ["install:orbstack", "install:colima", "other"]
    assert q(doc, "runtime")["default"] == "install:orbstack"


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
    assert "runtime:colima" not in by_id
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert not [a for a in doc["actions"] if a["id"].startswith("runtime:")]


def test_plan_for_existing_install_asks_mode_update_first(ctx_factory, tmp_path):
    env_file = tmp_path / "repo" / "consumer" / ".env"
    ctx = make(ctx_factory, exists=[env_file])
    doc = plan.build_install_plan(ctx, launcher=False, runtimes=[rt()])
    assert ids(doc)[0] == "mode"
    first = q(doc, "mode")["options"][0]
    assert first["value"] == "update" and first["recommended"]
    assert "keeps your data" in first["reason"] and "newest graph" in first["reason"]
    assert [o["value"] for o in q(doc, "mode")["options"]] == ["update", "repair"]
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
    ctx = make(ctx_factory, exists=[tmp_path / "repo" / "consumer" / ".env"])
    doc = plan.build_install_plan(ctx, launcher=True, runtimes=[rt()])
    assert q(doc, "install_dir") is None and q(doc, "mode") is not None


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
    ctx = make(ctx_factory, exists=[env_file], env={"EMBEDDINGTON_API_TOKEN": "CANARY-env"})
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


def _existing(ctx_factory, tmp_path, crontab):
    from installer.runner import RunResult

    class Cron:
        def __init__(self):
            self.calls = []

        def __call__(self, cmd, **kw):
            self.calls.append({"cmd": list(cmd)})
            if cmd[:2] == ["crontab", "-l"]:
                return RunResult(0, crontab, "")
            return RunResult(1, "", "")

    env_file = tmp_path / "repo" / "consumer" / ".env"
    return make(ctx_factory, exists=[env_file], run=Cron())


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


def test_fresh_install_still_defaults_updates_on_at_six(ctx_factory):
    doc = plan.build_install_plan(make(ctx_factory), launcher=False, runtimes=[rt()])
    assert q(doc, "updates")["default"] == "on"
    assert q(doc, "updates_time")["default"] == "06:00"
    assert not any(c["cmd"][:1] == ["crontab"] for c in make(ctx_factory).run.calls)
