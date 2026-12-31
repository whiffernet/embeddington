"""Every made-up computer for the rules about a container runtime (`test_runtime_table`).

A `World` is a computer: which runtimes are there and what state each is in, whether there is a
docker command, and what docker is set to use. It answers as docker would, it does what a text
says, and `false_in` tells what a text says that isn't so there. Nothing real is asked.
"""

import functools
import itertools
import re
from dataclasses import dataclass, field, replace

from installer import docker_case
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
    "podman-user": "/run/user/1000/podman/podman.sock",
    "podman-system": "/run/podman/podman.sock",
    "podman-machine": f"{HOME}/.local/share/containers/podman/machine/podman.sock",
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
# Docker without root comes with the engine's package, or from Docker's script into ~/bin; there it
# can also be without a service, to be started by hand.
OWN = ("home", "home runs", "by hand", "by hand runs")
# Podman has a socket for the user and one for the system, which only root may use. "linked" is
# with the package that has docker's own socket lead to the system's one.
_ON_LINUX = {
    "docker-engine": (CLOSED, RUNS, "refuses", "hangs", LEFT, "service"),
    "docker-desktop": (CLOSED, RUNS, LEFT),
    "rancher-desktop": (CLOSED, RUNS, LEFT),
    "rootless": (CLOSED, RUNS, *OWN, LEFT),
    "podman": (CLOSED, "user runs", "system refuses", "linked", "linked refuses"),
}
STATES = {
    "linux": {**_ON_LINUX, "colima": (CLOSED, RUNS)},
    "wsl2": _ON_LINUX,
    "darwin": {
        "orbstack": (CLOSED, RUNS),
        "docker-desktop": (CLOSED, RUNS, LEFT),
        "rancher-desktop": (CLOSED, RUNS, LEFT),
        "colima": (CLOSED, RUNS),
        "podman": (CLOSED, "user runs"),
    },
}
HERE = (CLOSED, RUNS, "refuses", "hangs", *OWN)
PODMAN = ("podman-user", "podman-system", "podman-machine")


# With three runtimes on one computer, the kinds that two show already are left out.
_WITH_TWO_OTHERS = {"rootless": ("home", LEFT), "podman": (CLOSED,)}


def can_be(runtimes):
    """Whether these can be on one computer."""
    have = dict(runtimes)
    engine, rootless = have.get("docker-engine"), have.get("rootless")
    if len(runtimes) > 2 and any(
        now not in _WITH_TWO_OTHERS.get(name, (now,)) for name, now in runtimes
    ):
        return False
    if rootless in (CLOSED, RUNS) and engine not in HERE:
        return False  # its program needs the engine's
    if rootless == LEFT and engine in HERE:
        return False  # with that program it isn't gone
    return not (engine and "linked" in have.get("podman", ""))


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
        brew: Whether a Mac has Homebrew.
    """

    platform: str
    runtimes: tuple = ()
    command: str = "here"
    chosen: str = "default"
    host: str | None = None
    variable: str | None = None
    far: str = "gone"
    brew: bool = True

    def __str__(self):
        there = "+".join(f"{n}={s}" for n, s in self.runtimes) or "nothing"
        return (
            f"{self.platform}:{there}:{self.command}:{self.chosen}:host={self.host}:"
            f"var={self.variable}:far={self.far}{'' if self.brew else ':no brew'}"
        )

    def at(self, name):
        return dict(self.runtimes).get(name)

    def put(self, name, now):
        have = {**dict(self.runtimes), name: now}
        if name == "docker-engine" and have.get("rootless") == LEFT:
            have["rootless"] = CLOSED  # the package brings the program that was missing
        return replace(self, runtimes=tuple(have.items()))

    def start(self, name):
        """It, started; a runtime that isn't there stays as it is."""
        now = self.at(name)
        if now not in HERE or now == "refuses":
            return self
        return self.put(name, now if now.endswith(RUNS) else f"{now} runs" if now in OWN else RUNS)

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
            if name in PODMAN:
                return "podman", self.podman(name)
            return ("far", self.far) if name == "far" else (name, self.state(name))
        if context == "far":
            return "far", self.far
        if context == "default":
            if self.platform == "darwin":
                return None
            if "linked" in (self.at("podman") or ""):
                return "podman", self.podman("podman-system")
            engine = self.at("docker-engine")
            if self.platform == "wsl2" and engine not in (RUNS, "refuses", "hangs"):
                for name in WINDOWS:
                    if self.at(name) == RUNS:
                        return name, RUNS
            return "docker-engine", engine
        name = next(n for n, c in CONTEXT.items() if c == context)
        return name, self.state(name)

    def state(self, name):
        now = self.at(name)
        return RUNS if now and now.endswith(RUNS) else now

    def podman(self, socket):
        """How one of Podman's sockets answers."""
        now = self.at("podman") or ""
        if socket == "podman-system":
            return "refuses" if "refuses" in now else CLOSED
        return RUNS if now == "user runs" else CLOSED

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
                if "hand" not in now:
                    have |= {f"{HOME}/.config/systemd/user/docker.service"}
                have |= {ROOTLESS} if now.endswith(RUNS) else set()
                own = {f"{HOME}/bin/dockerd", f"{HOME}/bin/dockerd-rootless.sh"}
                have |= own if now in OWN else set()
            elif name == "podman":
                have |= {SOCKET} if now == "linked refuses" else set()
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
        mac = self.platform == "darwin" and self.brew
        found["brew"] = "/opt/homebrew/bin/brew" if mac else None
        own, engine = self.at("rootless") in OWN, self.at("docker-engine") in HERE
        for program in ("dockerd", "dockerd-rootless.sh"):  # the engine's package has both
            found[program] = f"{HOME}/bin/{program}" if own else engine and f"/usr/bin/{program}"
        return found.get(name) or None

    def link(self, path):
        if "linked" in (self.at("podman") or "") and str(path).endswith("/run/docker.sock"):
            return SOCKETS["podman-system"]
        dead = self.command == "dead link" and str(path) == "/usr/bin/docker"
        return "/mnt/wsl/docker-desktop/cli-tools/usr/bin/docker" if dead else str(path)

    # What following the text does.

    def follow(self, todo):
        """The computer after somebody did what the text says, as far as it is for them."""
        now = self
        signs = todo.partition("If you don't use")[0]
        real = any(self.at(n) in HERE for words, n in STARTS.items() if words in signs.lower())
        real = real or ("belongs to it" in signs and self.far != "gone")
        for way in re.split(r"\. (?=Or:? |If |Then )", todo):
            if way.startswith(("If you don't use that", "If you don't use it")) and real:
                continue
            if way.startswith("If you want to go on with") and now.answers:
                continue
            named = re.match(r"If (.+?) is the one that runs", way)
            if named and self.state(by_name(named.group(1))) != RUNS:
                continue
            after = now.do(way)
            if after.answers:
                return after
            now = after if after != now and not way.startswith("Or") else now
        return now

    def do(self, way):
        now, low = self, way.lower()
        for words, name in STARTS.items():
            if words in low:
                now = now.start(name)
                if self.at(name) in HERE and brings(name, self.platform):
                    now = replace(now, command="here")
        if "start the one that belongs to it" in low or "start that one" in low:
            now = replace(now, far=RUNS if now.far != "gone" else "gone")
        if "Start your container runtime, or restart it" in way:
            there = now.behind(now.setting)
            now = now.start(there[0]) if there else now
        podman = now.at("podman")
        if podman and ("--user start podman.socket" in low or "podman machine start" in low):
            now = now.put("podman", "user runs")
        elif podman and "sudo systemctl start podman.socket" in low:
            now = now.put("podman", "linked refuses" if "linked" in podman else "system refuses")
        if podman and "set docker_host to" in low:
            machine = self.platform == "darwin"
            now = replace(now, host="podman-machine" if machine else "podman-user")
        if "usermod -aG docker" in way:
            now = now.put("docker-engine", RUNS)
        if re.search(r"install (docker engine|the package of docker engine)", low):
            now = replace(now.put("docker-engine", RUNS), command="here")
        if "Install one," in way and not self.runtimes:
            name = "orbstack" if self.platform == "darwin" else "docker-engine"
            now = replace(now.put(name, RUNS), command="here")
        if "install orbstack" in low:
            now = replace(now.put("orbstack", RUNS), command="here")
        if "brew install docker" in way:
            now = replace(now, command="here")
        if "to your PATH" in way:
            now = replace(now, command="here")
        unset = re.search(r"unset (DOCKER_\w+)( and DOCKER_CONTEXT)?", way)
        if unset and unset.group(1) == "DOCKER_HOST":
            now = replace(now, host=None)
        if unset and (unset.group(2) or unset.group(1) == "DOCKER_CONTEXT"):
            now = replace(now, variable=None)
        use = re.search(r"`docker context use ([\w-]+)`", way)
        if use:
            now = replace(now, chosen=use.group(1))
        return now

    # What is true there.

    def false_in(self, text):
        """What a text says or names that isn't so on this computer; empty when all of it is."""
        wrong = []
        for claim in HERE_IS:
            for names in re.findall(claim, text):
                for shown in re.split(r" and | or |, ", names):
                    if self.at(by_name(shown)) not in (HERE if shown != "Podman" else PODMAN_IS):
                        wrong.append(f"{shown} isn't here")
        if "Docker is running" in text and "refuses" not in (self.at("docker-engine") or ""):
            wrong.append("no Docker runs and refuses")
        if "the socket of Docker Engine" in text and not self.at("docker-engine"):
            wrong.append("that socket isn't Docker Engine's")
        for command in re.findall(r"`([^`]+)`", text):
            if not self.can_run(command, text):
                wrong.append(f"`{command}` can't be run")
        for command in PODMAN_SOCKETS:
            # Docker asks another socket, unless it is set to this one or that is said too.
            asks = self.host == PODMAN_SOCKETS[command] or "linked" in (self.at("podman") or "")
            if f"`{command}`" in text and not asks and "set DOCKER_HOST to" not in text:
                wrong.append(f"docker doesn't ask what `{command}` starts")
        return wrong

    def can_run(self, command, text):
        """Whether a command that a text names does what it is named for, here."""
        if " approve " in command:
            return True
        engine = self.at("docker-engine") in (*HERE, "service")
        rootless = self.at("rootless") or ""
        if command.startswith("docker context use "):
            name = command.rsplit(" ", 1)[1]
            return name in dict(self.contexts()) or name == "default"
        return {
            "sudo systemctl start docker": engine,
            "sudo service docker start": engine,
            "systemctl --user start docker": bool(rootless) and "hand" not in rootless,
            "dockerd-rootless.sh": rootless in OWN,
            "systemctl --user start podman.socket": bool(self.at("podman")),
            "sudo systemctl start podman.socket": bool(self.at("podman")),
            "podman machine start": bool(self.at("podman")) and self.platform == "darwin",
            "colima start": bool(self.at("colima")),
            "brew install docker docker-compose docker-buildx": self.brew
            or "Install Homebrew (https://brew.sh)" in text,
            "sudo usermod -aG docker $USER": self.at("docker-engine") == "refuses",
            "newgrp docker": self.at("docker-engine") == "refuses",
            "far": "far" in dict(self.contexts()),
            "desktop-linux": "desktop-linux" in dict(self.contexts()),
            "rancher-desktop": "rancher-desktop" in dict(self.contexts()),
        }[command]


PODMAN_SOCKETS = {
    "systemctl --user start podman.socket": "podman-user",
    "sudo systemctl start podman.socket": "podman-system",
    "podman machine start": "podman-machine",
}
PODMAN_IS = _ON_LINUX["podman"]
_NAME = r"[A-Z]\w+(?: Desktop| Engine| without root)?"
_NAMES = rf"\b({_NAME}(?:(?:, | and | or ){_NAME})*)"
# The sentences that say that a runtime is on the computer.
HERE_IS = (
    _NAMES + r" (?:is|are) here\.",
    _NAMES + r" is installed",
    _NAMES + r" alone doesn't bring it",
    _NAMES + r" on Windows doesn't answer here",
    r"[Ii]f docker should (?:use|run on) (Podman)",
)
STARTS = {
    "open orbstack": "orbstack",
    "open docker desktop": "docker-desktop",
    "open rancher desktop": "rancher-desktop",
    "`colima start`": "colima",
    "start docker engine": "docker-engine",
    "start your own docker without root": "rootless",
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
    env: dict = field(default_factory=dict)

    def adopted(self):
        """Whether the wizard put the folder of the command on its own PATH."""
        return self.world.docker().rpartition("/")[0] in self.env.get("PATH", "").split(":")

    def __call__(self, cmd, **_kw):
        self.said.append(" ".join(cmd))
        w = self.world
        if cmd[0] not in ("docker", w.docker()) or w.docker() is None:
            if w.command == "stand-in" and cmd[0] == "docker":
                said = "The command 'docker' could not be found in this WSL 2 distro."
                return RunResult(1, "", said)
            return RunResult(127, "", f"command not found: {cmd[0]}")
        if cmd[0] == "docker" and w.command != "here" and not self.adopted():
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
    podman = ["podman-machine"] if platform == "darwin" else ["podman-user", "podman-system"]
    podman = podman if "podman" in dict(runtimes) else []
    if platform == "wsl2":
        names = [n for n in names if n not in WINDOWS]
    # A context can also be left from a runtime of which nothing else is.
    left = ["docker-desktop"] if platform != "wsl2" else []
    for context in dict.fromkeys(["default", *(CONTEXT[n] for n in [*names, *left])]):
        yield context, None, None, "gone"
    for name in dict.fromkeys(n for n in [*names, *left] if n != "docker-desktop" or left):
        yield "default", name, None, "gone"
    for name in podman:
        yield "default", name, None, "gone"
    yield "far", None, None, "gone"
    yield "default", "far", None, "gone"
    if len(runtimes) > 2:
        return
    yield "default", None, "far", "gone"
    yield "far", None, None, CLOSED
    yield "default", "far", None, CLOSED
    yield "default", None, "far", CLOSED
    # A variable beats what was chosen, and DOCKER_HOST beats DOCKER_CONTEXT.
    named = dict.fromkeys(["default", *(CONTEXT[n] for n in names)])
    for variable in named:
        yield "far", None, variable, "gone"
    for host in ("far", *names, *podman):
        for variable in ("far", "default") if len(runtimes) > 1 else ("far", *named):
            yield "default", host, variable, "gone"


def worlds():
    for platform, states in STATES.items():
        each = [(name, now) for name, all_of in states.items() for now in all_of]
        for size in range(4):
            for runtimes in itertools.combinations(each, size):
                if len({name for name, _now in runtimes}) < size or not can_be(runtimes):
                    continue
                for context, host, variable, far in settings(platform, runtimes):
                    yield World(platform, runtimes, "here", context, host, variable, far)
                for host in (None, "far"):
                    yield World(platform, runtimes, "missing", host=host)
                    yield World(platform, runtimes, "off path", host=host)
                if platform == "darwin":
                    yield World(platform, runtimes, "missing", brew=False)
                if platform == "wsl2" and dict(runtimes).get("docker-desktop") in HERE:
                    yield World(platform, runtimes, "stand-in")
                    yield World(platform, runtimes, "dead link")


@functools.cache
def every():
    return tuple(worlds())
