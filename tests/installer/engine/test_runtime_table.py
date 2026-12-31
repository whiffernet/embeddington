"""The rules that hold for every computer, whatever is on it and however docker is set up.

The computers are `made_up.World`: every combination that can exist is tried, and each rule is one
test over all of them. `World.follow` does what the text says, by its words and commands alone, so
that the text itself is tested. Nothing real is asked.
"""

import dataclasses
import functools
import io
import re
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from rich.console import Console

from installer import docker_case, docker_ladder, docker_probe, state, status
from installer.engine import appliers, plan
from installer.errors import SetupError
from tests.installer.engine.made_up import (
    CLOSED,
    HERE,
    HOME,
    LEFT,
    RUNS,
    Docker,
    World,
    brings,
    every,
)


def off():
    return [w for w in every() if not w.answers]


@pytest.fixture(autouse=True)
def _made_up(monkeypatch):
    monkeypatch.setattr(appliers, "_read_os_release", lambda: "ID=ubuntu\n")
    monkeypatch.setattr(docker_case, "_leads_to", lambda path: _made_up.world.link(path))


@functools.cache
def look(world):
    """The case, as `status`, `logs` and `metrics` get it."""
    _made_up.world = world
    ctx = computer(world)
    return docker_probe.case_for(ctx, ctx.run(["docker", "info"]))


@dataclass
class Ctx:
    """What the plan's runtime question reads of an EngineContext."""

    run: object
    platform: str
    which: object
    exists: object
    env: dict
    home: Path = Path(HOME)


def computer(world):
    _made_up.world = world
    files = world.files()
    env = world.env()
    run = Docker(world, env=env)
    return Ctx(run, world.platform, world.which, lambda p: str(p) in files, env)


@functools.cache
def question(world):
    ctx = computer(world)
    runtimes = docker_probe.rank_runtimes(docker_probe.find_runtimes(ctx))
    asked = dataclasses.asdict(plan._runtime_question(ctx, runtimes))
    return asked["options"], next(o["value"] for o in asked["options"] if o["recommended"])


@functools.cache
def wizard(world):
    """``(what it queued, the card, all it said)``; the card is None when it went on."""
    ctx, out, queued = computer(world), Console(file=io.StringIO(), width=2000), []
    try:
        docker_ladder.ensure_docker(
            out, ctx.run, platform="macos" if world.platform == "darwin" else world.platform,
            assume_yes=True, which=ctx.which, exists=ctx.exists, home=ctx.home, env=ctx.env,
            sleep=lambda _s: None, wait_seconds=5, os_release_text="ID=ubuntu\n",
            propose=lambda _kind, params, _why: queued.append(params["runtime"]) or "p1",
        )  # fmt: skip
    except SetupError as err:
        return queued, err, f"{out.file.getvalue()} {err.friendly} {err.fix}"
    return queued, None, out.file.getvalue()


def all_of(broken):
    """Fail with the first few computers that break a rule, and how many there are."""
    assert not broken, f"{len(broken)} computers, such as:\n" + "\n".join(map(str, broken[:12]))


def test_there_are_enough_computers_and_every_way_on_is_among_them():
    assert len(every()) > 5000
    assert {look(w).way for w in off()} == set(docker_case._WORDS)


# --- 1. What is here is never to be installed ------------------------------------------------


def test_1_what_is_installed_is_never_recommended_for_an_install():
    broken = []
    for world in off():
        case, (options, default) = look(world), question(world)
        what, todo = docker_case.words(case)
        named = [n for n in ("docker-engine", "orbstack", "colima") if world.at(n) in HERE]
        offers = [o["value"].partition(":")[2] for o in options if "install:" in o["value"]]
        texts = {"docker-engine": r"[Ii]nstall (the package of )?Docker Engine"}
        said = [n for n in named if re.search(texts.get(n, "[Ii]nstall OrbStack"), todo)]
        if world.command == "missing" and "command is missing" in what:
            assert default.startswith("install:") or not world.brew
            continue
        if said or set(offers) & set(named):
            broken.append((str(world), said, offers, todo))
    all_of(broken)


# --- 2. What only docker's setting hides ------------------------------------------------------


def test_2_a_runtime_that_only_a_setting_hides_is_reached_by_changing_the_setting():
    broken = []
    for world in off():
        free = replace(world, host=None, variable=None)
        contexts = [c for c, _now in world.contexts() if c != "far"]
        if world.command != "here" or not any(replace(free, chosen=c).answers for c in contexts):
            continue
        _what, todo = docker_case.words(look(world))
        changed = world.do(todo)
        fixed = [
            c for c in re.findall(r"`docker context use ([\w-]+)`", todo)
            if replace(changed, chosen=c, far=world.far, runtimes=world.runtimes).answers
        ]  # fmt: skip
        if not fixed and not world.follow(todo).answers:
            broken.append((str(world), todo))
        elif changed.setting == world.setting:
            broken.append((str(world), "the setting stays", todo))
    all_of(broken)


# --- 3 and 4. No loops, and always a way on ---------------------------------------------------


def test_3_and_4_following_the_text_leads_to_a_runtime_that_answers_without_a_loop():
    broken = []
    for world in off():
        now, seen = world, []
        while not now.answers:
            said = docker_case.words(look(now))
            wrong = now.false_in(" ".join(said))
            if wrong:
                broken.append((str(world), "->", str(now), wrong))
                break
            if said in seen or len(seen) > 5:
                broken.append((str(world), "->", str(now), said))
                break
            seen.append(said)
            now = now.follow(said[1])
    all_of(broken)


# --- 5. One way, whoever is asked -------------------------------------------------------------


def right(world):
    """The answer that is right for the plan and the wizard, worked out from the computer alone.

    What is there is used. A trace of one that may be there is too, with an install as the
    other choice. Without a docker command only an app that brings one, or its trace, helps.
    """
    have = [name for name, now in world.runtimes if now in HERE and name != "podman"]
    traces = [name for name, now in world.runtimes if now in (LEFT, "service")]
    if world.command in ("here", "off path"):
        far = world.host == "far" or "far" in dict(world.contexts())
        if have or traces or far or world.at("podman"):
            return "use"
    elif world.command != "missing":  # what Docker Desktop on Windows leaves of it while closed
        return "use"
    elif any(brings(name, world.platform) for name in have or traces):
        return "use"
    if world.platform != "darwin":
        return "install:docker-engine"
    if not world.brew:
        return "other"
    return "install:colima" if "colima" in have else "install:orbstack"


def test_5_the_plan_and_the_wizard_give_the_right_answer_and_the_text_says_it():
    broken = []
    for world in off():
        want, default = right(world), question(world)[1]
        queued, err, _said = wizard(world)
        if world.command == "off path" and replace(world, command="here").answers:
            code, queues = None, []  # both use it where it is, and it answers
        elif want == "use":
            code, queues = "EMB-21", []
        elif "colima" in dict(world.runtimes) and world.platform == "darwin":
            code, queues = "EMB-22", []  # its steps are for a person
        else:
            code, queues = "EMB-20", [want.partition(":")[2]] if want != "other" else []
        got = (default, err and err.code, queued)
        if got != (want, code, queues):
            broken.append((str(world), got, (want, code, queues)))
        todo = docker_case.words(look(world))[1]
        if world.command != "off path" and (want == "use") is todo.startswith(("Install", "Get")):
            broken.append((str(world), todo))
    all_of(broken)


def test_5_the_plan_and_the_wizard_say_the_words_of_the_table():
    broken = []
    for world in off():
        case = look(world)
        if world.command == "off path" or case.install_first or case.way == docker_case.JOIN_GROUP:
            continue
        if not docker_ladder._tells_more(case):
            continue
        todo = docker_case.words(case)[1].removesuffix(".")
        use = next(o for o in question(world)[0] if o["value"] == "use")
        told = f"{use['label']} {use['reason']}"
        plain = docker_case.runtime_name(case.name) in told or "it's running" in told
        if todo not in wizard(world)[2] or not (todo in told or plain):
            broken.append((str(world), todo, told))
    all_of(broken)


def use_reason(world):
    """What the plan says about using what is there."""
    return next(o["reason"] for o in question(world)[0] if o["value"] == "use")


def test_the_plan_says_only_how_to_select_a_runtime_that_runs():
    world = World("linux", (("docker-engine", RUNS),), chosen="far")
    assert use_reason(world) == (
        "it's running, but docker is set to use something else: "
        "select it with `docker context use default`"
    )


def test_the_plan_says_what_would_have_to_be_somewhere_else():
    without = World("linux", (("docker-engine", CLOSED),), "missing")
    assert use_reason(without).endswith("Choose this if you have the command somewhere else")
    assert use_reason(World("linux", ())).endswith("Choose this if you have one somewhere else")


@pytest.mark.parametrize(
    ("runtime", "refuses"),
    [(("docker-engine", "refuses"), True), (("podman", "linked refuses"), False)],
)
def test_only_docker_engine_refuses_a_user_who_is_not_in_its_group(runtime, refuses):
    """An install of Docker Engine counts as done then, which a refusing Podman must not mean."""
    found = docker_probe.find_runtimes(computer(World("linux", (runtime,))))
    assert any(rt.refuses_user for rt in found) is refuses


def test_5_status_says_it_too():
    broken = []
    for world in off():
        ctx = computer(world)

        def case(info, ctx=ctx):
            return docker_probe.case_for(ctx, info)

        def nothing():
            raise OSError("down")

        found = state.detect_state(
            Path("/nowhere"), ctx.run, nothing, nothing, env={}, home=Path("/nowhere"),
            docker_case=case,
        )  # fmt: skip
        said, it = status._docker_fix(found), look(world)
        if it.way == docker_case.INSTALL and world.command != "here":
            good = said.startswith("Install")
        else:
            good = docker_case.words(it)[1].removesuffix(".") in said or not it.says_more
        if not good:
            broken.append((str(world), said))
    all_of(broken)


# --- 7. No false sentence ---------------------------------------------------------------------

# The wizard's list of every way to start one, for a runtime that is only stopped.
EVERY_WAY = re.compile(r"(Docker is installed but|Start it manually).*?(answers|re-run|done)", re.S)


def test_7_what_a_text_calls_here_is_here_and_its_commands_can_be_run():
    broken = []
    for world in off():
        what, todo = docker_case.words(look(world))
        reasons = [o["reason"] for o in question(world)[0] if o["value"] == "use"]
        texts = {"text": f"{what} {todo}", "plan": " ".join(reasons)}
        _queued, err, said = wizard(world)
        if err is not None and docker_ladder._tells_more(look(world)):
            texts["wizard"] = f"{err.friendly} {err.fix}"
        if not world.brew and "brew install" in said and "Install Homebrew" not in said:
            broken.append((str(world), "wizard", "no brew here"))
        for who, text in texts.items():
            wrong = world.false_in(EVERY_WAY.sub("", text))
            if wrong:
                broken.append((str(world), who, wrong))
    all_of(broken)


def test_7_who_gives_a_runtime_up_is_not_sent_back_to_it():
    broken, seen = [], 0
    for world in off():
        case = look(world)
        _what, todo = docker_case.words(case)
        _first, given_up, instead = todo.partition("If you don't use it any more, ")
        seen += bool(given_up)
        instead = instead.partition(" If ")[0]  # what follows is for who does use it
        if given_up and any(docker_case.runtime_name(name) in instead for name in case.names):
            broken.append((str(world), todo))
    assert seen
    all_of(broken)


def test_7_every_sentence_of_a_text_is_finished():
    broken = []
    for world in off():
        text = " ".join(docker_case.words(look(world)))
        if re.search(r"[,:;]\s*\.|\s\.(\s|$)|\.\.|  ", text):
            broken.append((str(world), text))
    all_of(broken)


# --- 6. A healthy computer --------------------------------------------------------------------


def test_6_where_docker_answers_nothing_else_is_asked_or_said(monkeypatch):
    def never(*_args, **_kwargs):
        raise AssertionError("nothing is wrong here")

    monkeypatch.setattr(docker_case, "case_of", never)
    for world in every():
        if not world.answers:
            continue
        ctx = computer(world)
        found = docker_probe.find_runtimes(ctx)
        asked = [name for name, current in sorted(world.contexts(), key=lambda c: not c[1])]
        docker = world.docker()
        assert ctx.run.said == [
            f"{docker} context ls --format {{{{.Name}}}}\\t{{{{.Current}}}}",
            f"{docker} compose version --short",
            *(f"{docker} --context {c} info --format {{{{.ServerVersion}}}}" for c in asked[:6]),
        ], str(world)
        assert not any(rt.case or rt.gone for rt in found)
        options, default = question(world)
        assert default == "use" and options[0]["reason"].startswith("it's running and answered")
        assert wizard(world) == ([], None, "")


# --- answers from an earlier run --------------------------------------------------------------


def test_answers_of_a_stopped_install_still_go_somewhere():
    """An install that is still offered can be proposed; one that isn't means using what is here."""
    broken = []
    for world in every():
        ctx = computer(world)
        options, _default = question(world)
        doc = {
            "questions": [{"id": "runtime", "options": options}],
            "findings": [{"key": "os", "evidence": {"platform": world.platform}}],
        }
        mine = ["orbstack", "colima"] if world.platform == "darwin" else ["docker-engine"]
        offered = [o["value"] for o in options]
        for name in mine:
            means = plan._as_it_is_now(doc, "runtime", f"install:{name}")
            if means == "use" and "use" in offered:
                # Without Homebrew nothing installs it; the wizard then says what is missing.
                if world.brew and world.at(name) not in HERE and question(world)[1] != "use":
                    broken.append((str(world), name, "became use"))
                continue
            if means not in offered:
                if means != f"install:{name}":
                    broken.append((str(world), name, f"became {means}, which isn't offered"))
                # Refused with the choices: nothing can install it, and nothing is here to use.
                if world.brew or "use" in offered:
                    broken.append((str(world), means, offered))
                continue
            if name == "colima":
                continue  # its steps are shown, and nothing is proposed
            try:
                appliers.RuntimeInstall().preview(ctx, {"runtime": name})
            except SetupError as err:
                broken.append((str(world), name, str(err)))
    all_of(broken)
