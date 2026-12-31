"""The rules that hold for every computer, whatever is on it and however docker is set up.

A `World` is a made-up computer: which runtimes are there and what state each is in, whether there
is a docker command, and what docker is set to use. Every combination that can exist is tried, and
each rule is one test over all of them. `World.follow` does what the text says, by its words and
commands alone, so that the text itself is tested. Nothing real is asked.
"""

import dataclasses
import functools
import io
import itertools
import re
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest
from rich.console import Console

from installer import docker_case, docker_ladder, docker_probe, state, status
from installer.engine import appliers, plan
from installer.errors import SetupError
from installer.runner import RunResult

HOME = "/home/t"
SOCKET = "/var/run/docker.sock"
ROOTLESS = "/run/user/1000/docker.sock"
FAR = "tcp://10.0.0.2:2375"
APPS = {
    "orbstack": "/Applications/OrbStack.app",
    "docker-desktop": "/Applications/Docker.app",
    "rancher-desktop": "/Applications/Rancher Desktop.app",
}
WINDOWS = {
    "docker-desktop": "/mnt/c/Program Files/Docker/Docker",
    "rancher-desktop": "/mnt/c/Program Files/Rancher Desktop",
}
SOCKETS = {
    "orbstack": f"{HOME}/.orbstack/run/docker.sock",
    "docker-desktop": f"{HOME}/.docker/run/docker.sock",
    "colima": f"{HOME}/.colima/default/docker.sock",
    "rancher-desktop": f"{HOME}/.rd/docker.sock",
    "docker-engine": SOCKET,
    "rootless": ROOTLESS,
}
CONTEXT = {
    "orbstack": "orbstack",
    "docker-desktop": "desktop-linux",
    "colima": "colima",
    "rancher-desktop": "rancher-desktop",
    "docker-engine": "default",
    "rootless": "rootless",
}
# What each runtime can be. "left" is a trace of one that is gone; "service" is a second kind.
CLOSED, RUNS, LEFT = "closed", "runs", "left"
STATES = {
    "linux": {
        "docker-engine": (CLOSED, RUNS, "refuses", "hangs", LEFT, "service"),
        "docker-desktop": (CLOSED, RUNS, LEFT),
        "rancher-desktop": (CLOSED, RUNS, LEFT),
        "colima": (CLOSED, RUNS),
        "rootless": (CLOSED, RUNS, LEFT),
        "podman": (CLOSED,),
    },
    "wsl2": {
        "docker-engine": (CLOSED, RUNS, "refuses", "hangs", LEFT, "service"),
        "docker-desktop": (CLOSED, RUNS, LEFT),
        "rancher-desktop": (CLOSED, RUNS, LEFT),
        "rootless": (CLOSED, RUNS, LEFT),
        "podman": (CLOSED,),
    },
    "darwin": {
        "orbstack": (CLOSED, RUNS),
        "docker-desktop": (CLOSED, RUNS, LEFT),
        "rancher-desktop": (CLOSED, RUNS, LEFT),
        "colima": (CLOSED, RUNS),
        "podman": (CLOSED,),
    },
}
HERE = (CLOSED, RUNS, "refuses", "hangs")


@dataclass(frozen=True)
class World:
    """A made-up computer.

    Attributes:
        platform: "linux", "wsl2" or "darwin".
        runtimes: ``((name, state), ...)`` for what is there; see `STATES`.
        command: "here", "missing", "off path", or on WSL2 "stand-in" and "dead link".
        chosen: The current context.
        host: DOCKER_HOST: a runtime's name, "far" or None.
        variable: DOCKER_CONTEXT, or None.
        far: Whether the computer behind the context `far` is still there: "gone" or "closed".
    """

    platform: str
    runtimes: tuple = ()
    command: str = "here"
    chosen: str = "default"
    host: str | None = None
    variable: str | None = None
    far: str = "gone"

    def __str__(self):
        there = "+".join(f"{n}={s}" for n, s in self.runtimes) or "nothing"
        return (
            f"{self.platform}:{there}:{self.command}:{self.chosen}:host={self.host}:"
            f"var={self.variable}:far={self.far}"
        )

    def at(self, name):
        return dict(self.runtimes).get(name)

    def put(self, name, now):
        return replace(self, runtimes=tuple({**dict(self.runtimes), name: now}.items()))

    # What docker says there.

    @property
    def setting(self):
        """The context or address in use."""
        return self.host and f"host:{self.host}" or self.variable or self.chosen

    def behind(self, context):
        """``(runtime, state)`` that answers for a context, or None."""
        if context.startswith("host:"):
            name = context.removeprefix("host:")
            if name == "docker-engine":  # the same socket, whoever listens there
                return self.behind("default")
            return ("far", self.far) if name == "far" else (name, self.at(name))
        if context == "far":
            return "far", self.far
        if context == "default":
            if self.platform == "darwin":
                return None
            engine = self.at("docker-engine")
            if self.platform == "wsl2" and engine not in (RUNS, "refuses", "hangs"):
                for name in WINDOWS:
                    if self.at(name) == RUNS:
                        return name, RUNS
            return "docker-engine", engine
        name = next(n for n, c in CONTEXT.items() if c == context)
        return name, self.at(name)

    def address(self, context):
        if context.startswith("host:"):
            name = context.removeprefix("host:")
            return FAR if name == "far" else f"unix://{SOCKETS[name]}"
        if context == "far":
            return FAR
        name = next(n for n, c in CONTEXT.items() if c == context)
        return f"unix://{SOCKETS[name]}"

    @property
    def answers(self):
        there = self.behind(self.setting)
        return self.command == "here" and there is not None and there[1] == RUNS

    def contexts(self):
        extra = ["far"] if "far" in (self.chosen, self.variable) else []
        own = [
            CONTEXT[name]
            for name, _state in self.runtimes
            if name in CONTEXT and not (self.platform == "wsl2" and name in WINDOWS)
        ]
        # DOCKER_HOST is shown as the default context.
        now = "default" if self.host else self.variable or self.chosen
        names = dict.fromkeys(["default", now, self.chosen, *own, *extra])
        return [(name, name == now) for name in names]

    def env(self):
        env = {"PATH": "/usr/bin", "XDG_RUNTIME_DIR": "/run/user/1000"}
        if self.host:
            env["DOCKER_HOST"] = self.address(f"host:{self.host}")
        if self.variable:
            env["DOCKER_CONTEXT"] = self.variable
        return env

    def docker(self):
        """Where the docker command is, or None."""
        return {
            "here": "/usr/bin/docker",
            "off path": "/opt/homebrew/bin/docker",
        }.get(self.command)

    def files(self):
        have = {self.docker()} - {None}
        for name, now in self.runtimes:
            if name == "docker-engine":
                have |= {"/usr/bin/dockerd"} if now in HERE else set()
                have |= {SOCKET} if now in (LEFT, RUNS, "refuses", "hangs") else set()
                have |= {"/etc/systemd/system/docker.service"} if now == "service" else set()
            elif name == "rootless":
                have |= {f"{HOME}/.config/systemd/user/docker.service"}
                have |= {ROOTLESS} if now == RUNS else set()
            elif now == LEFT:
                have |= {f"{HOME}/{'.rd' if name == 'rancher-desktop' else '.docker/desktop'}"}
            elif name in APPS:
                places = {"darwin": APPS, "wsl2": WINDOWS}.get(self.platform, {})
                have |= {places.get(name, f"/opt/{name}")}
        return have

    def which(self, name):
        found = {"docker": self.docker() if self.command == "here" else None}
        found["colima"] = "/opt/x/colima" if self.at("colima") else None
        found["podman"] = "/usr/bin/podman" if self.at("podman") else None
        found["brew"] = "/opt/homebrew/bin/brew" if self.platform == "darwin" else None
        return found.get(name)

    def link(self, path):
        dead = self.command == "dead link" and str(path) == "/usr/bin/docker"
        return "/mnt/wsl/docker-desktop/cli-tools/usr/bin/docker" if dead else str(path)

    # What following the text does.

    def follow(self, todo):
        """The computer after somebody did what the text says, as far as it is for them."""
        now = self
        named = [n for words, n in STARTS.items() if words in todo]
        real = any(self.at(name) in HERE for name in named)
        real = real or ("belongs to it" in todo and self.far != "gone")
        for way in re.split(r"\. (?=Or: |If |Then )", todo):
            if way.startswith(("If you don't use that", "If you don't use it")) and real:
                continue
            if way.startswith("If you want to go on with") and now.answers:
                continue
            named = re.match(r"If (.+?) is the one that runs", way)
            if named and self.at(by_name(named.group(1))) != RUNS:
                continue
            after = now.do(way)
            if after.answers:
                return after
            now = after if after != now and not way.startswith("Or: ") else now
        return now

    def do(self, way):
        now = self
        for words, name in STARTS.items():
            if words in way and now.at(name) in HERE:
                now = now.put(name, RUNS if now.at(name) != "refuses" else "refuses")
                if brings(name, self.platform):
                    now = replace(now, command="here")
        if "Start the one that belongs to it" in way or "Start that one" in way:
            now = replace(now, far=RUNS if now.far != "gone" else "gone")
        if "Start your container runtime, or restart it" in way:
            there = now.behind(now.setting)
            if there and there[1] in HERE:
                now = now.put(there[0], RUNS)
        if "usermod -aG docker" in way:
            now = now.put("docker-engine", RUNS)
        if re.search(r"[Ii]nstall (Docker Engine|the package of Docker Engine)", way):
            now = replace(now.put("docker-engine", RUNS), command="here")
        if "Install one," in way and not self.runtimes:
            name = "orbstack" if self.platform == "darwin" else "docker-engine"
            now = replace(now.put(name, RUNS), command="here")
        if re.search(r"[Ii]nstall OrbStack", way):
            now = replace(now.put("orbstack", RUNS), command="here")
        if "brew install docker" in way:
            now = replace(now, command="here")
        if "to your PATH" in way:
            now = replace(now, command="here")
        if "unset DOCKER_HOST" in way:
            now = replace(now, host=None)
        if "unset DOCKER_CONTEXT" in way:
            now = replace(now, variable=None)
        use = re.search(r"`docker context use ([\w-]+)`", way)
        if use:
            now = replace(now, chosen=use.group(1))
        return now


STARTS = {
    "Open OrbStack": "orbstack",
    "Open Docker Desktop": "docker-desktop",
    "Open Rancher Desktop": "rancher-desktop",
    "`colima start`": "colima",
    "sudo systemctl start docker`": "docker-engine",
    "`systemctl --user start docker`": "rootless",
}


def by_name(shown):
    return next(name for name, known in docker_case.RUNTIME_NAMES.items() if known == shown)


def brings(name, platform):
    return name in ("orbstack", "rancher-desktop") or (
        name == "docker-desktop" and platform != "linux"
    )


@dataclass
class Docker:
    """The commands of a `World`; ``said`` is what was run."""

    world: World
    said: list = field(default_factory=list)

    def __call__(self, cmd, **_kw):
        self.said.append(" ".join(cmd))
        w = self.world
        if cmd[0] not in ("docker", w.docker()) or w.docker() is None:
            if w.command == "stand-in" and cmd[0] == "docker":
                said = "The command 'docker' could not be found in this WSL 2 distro."
                return RunResult(1, "", said)
            return RunResult(127, "", f"command not found: {cmd[0]}")
        if cmd[0] == "docker" and w.command != "here":
            return RunResult(127, "", "command not found: docker")
        rest, context = list(cmd[1:]), w.setting
        if rest[0] == "--context":
            # With DOCKER_HOST, the default context is that address.
            context = w.setting if rest[1] == "default" and w.host else rest[1]
            rest = rest[2:]
        if rest[:2] == ["context", "ls"]:
            whole = "Current" in rest[-1]
            rows = [f"{n}\t{str(c).lower()}" if whole else n for n, c in w.contexts()]
            return RunResult(0, "\n".join(rows) + "\n", "")
        if rest[:2] == ["context", "inspect"]:
            now = next(n for n, c in w.contexts() if c)
            return RunResult(0, f'[{{"Name": "{now}", "Endpoints": {{}}}}]', "")
        if rest[:2] == ["compose", "version"]:
            return RunResult(0, "2.29.0\n", "")
        there = w.behind(context)
        now = there[1] if there else None
        address = w.address(context)
        if now == RUNS:
            return RunResult(0, "29.1.0\n", "")
        if now == "refuses":
            said = f"permission denied while trying to connect to the docker API at {address}"
        elif now == "hangs":
            return RunResult(docker_case.RC_TIMEOUT, "", "")
        else:
            said = f"Cannot connect to the Docker daemon at {address}. Is the daemon running?"
        return RunResult(1, "", said)


def settings(platform, runtimes):
    """Every way docker can be set up there: ``(context, DOCKER_HOST, DOCKER_CONTEXT, far)``."""
    names = [n for n, _s in runtimes if n in CONTEXT]
    if platform == "wsl2":
        names = [n for n in names if n not in WINDOWS]
    # A context can also be left from a runtime of which nothing else is.
    left = ["docker-desktop"] if platform != "wsl2" else []
    for context in dict.fromkeys(["default", *(CONTEXT[n] for n in [*names, *left])]):
        yield context, None, None, "gone"
    for name in dict.fromkeys(n for n in [*names, *left] if n != "docker-desktop" or left):
        yield "default", name, None, "gone"
    for far in ("gone", CLOSED):
        yield "far", None, None, far
        yield "default", "far", None, far
        yield "default", None, "far", far


def worlds():
    for platform, states in STATES.items():
        each = [(name, now) for name, all_of in states.items() for now in all_of]
        for size in range(4):
            for runtimes in itertools.combinations(each, size):
                if len({name for name, _now in runtimes}) < size:
                    continue
                for context, host, variable, far in settings(platform, runtimes):
                    yield World(platform, runtimes, "here", context, host, variable, far)
                for host in (None, "far"):
                    yield World(platform, runtimes, "missing", host=host)
                    yield World(platform, runtimes, "off path", host=host)
                if platform == "wsl2" and dict(runtimes).get("docker-desktop") in HERE:
                    yield World(platform, runtimes, "stand-in")
                    yield World(platform, runtimes, "dead link")


@functools.cache
def every():
    return tuple(worlds())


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
    return Ctx(Docker(world), world.platform, world.which, lambda p: str(p) in files, world.env())


@functools.cache
def question(world):
    ctx = computer(world)
    runtimes = docker_probe.rank_runtimes(docker_probe.find_runtimes(ctx))
    asked = dataclasses.asdict(plan._runtime_question(ctx, runtimes))
    return asked["options"], next(o["value"] for o in asked["options"] if o["recommended"])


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
            assert default.startswith("install:")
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
            if said in seen or len(seen) > 5:
                broken.append((str(world), "->", str(now), said))
                break
            seen.append(said)
            now = now.follow(said[1])
    all_of(broken)


# --- 5. One way, whoever is asked -------------------------------------------------------------


def test_5_the_default_the_text_and_the_wizard_name_the_same_way():
    broken = []
    for world in off():
        case, (options, default), (queued, err, said) = look(world), question(world), wizard(world)
        what, todo = docker_case.words(case)
        if world.command == "off path":  # the plan and the wizard use it where it is
            if err is None and default != "use":
                broken.append((str(world), default, "goes on"))
            continue
        install = f"install:{case.install}" if case.install_first else "use"
        if default != install or err is None:
            broken.append((str(world), default, install))
        elif case.install == "colima":
            if err.code != "EMB-22" or "brew install colima docker " not in said or queued:
                broken.append((str(world), "colima", said))
        elif case.install_first:
            if [f"install:{q}" for q in queued] != [install] or err.code != "EMB-20":
                broken.append((str(world), queued, err.code))
        elif err.code != "EMB-21" or queued:
            broken.append((str(world), queued, err.code))
        elif docker_ladder._tells_more(case) and case.way != docker_case.JOIN_GROUP:
            use = next(o for o in options if o["value"] == "use")
            named = case.way == docker_case.START and docker_case.runtime_name(case.name)
            told = f"{use['label']} {use['reason']}"
            if todo not in said and todo.removesuffix(".") not in said:
                broken.append((str(world), todo, said))
            if todo.removesuffix(".") not in told and not (named and named in told):
                broken.append((str(world), todo, said, use))
    all_of(broken)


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
            if means == "use":
                if world.at(name) not in HERE and not question(world)[1] == "use":
                    broken.append((str(world), name, "became use"))
                continue
            if means not in offered:
                broken.append((str(world), means, offered))
            if name == "colima":
                continue  # its steps are shown, and nothing is proposed
            try:
                appliers.RuntimeInstall().preview(ctx, {"runtime": name})
            except SetupError as err:
                broken.append((str(world), name, str(err)))
    all_of(broken)
