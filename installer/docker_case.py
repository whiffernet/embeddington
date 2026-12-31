"""Why the container runtime can't be used, and what a person does about it.

Three questions are answered first, each by itself: is the docker command here (`_command`), what
is docker set to use and how did that answer (`_setting`, `_reply`), and which runtimes are on this
computer or hinted at (`_installed`, `_hints`). `_way` then takes the way on from those answers,
and `_WORDS` says it. The plan, the wizard, `status`, `logs` and `metrics` all read that one table.

Nothing here runs a command, and nothing here is asked while a runtime answers.
"""

import os
import re
import shlex
from dataclasses import dataclass, field
from pathlib import Path

RC_TIMEOUT = 124  # `docker_probe.docker_info` gives it for a docker that didn't answer in time

# Where a docker CLI lives when it is installed but not on this shell's PATH. Ordered
# most- to least-specific; "~" is resolved against the caller's home. This list only
# decides what to STAT — a path that isn't on disk is never mentioned to the user.
CANDIDATE_PATHS = (
    "~/.orbstack/bin/docker",  # OrbStack (PATH comes from a shell-init edit)
    "~/.rd/bin/docker",  # Rancher Desktop
    "~/.docker/bin/docker",  # recent Docker Desktop
    "/usr/local/bin/docker",  # Docker Desktop's symlink, Colima on Intel
    "/opt/homebrew/bin/docker",  # Homebrew on Apple silicon (Colima's client)
    "/Applications/Docker.app/Contents/Resources/bin/docker",  # Desktop, symlinks declined
    "/Applications/OrbStack.app/Contents/MacOS/xbin/docker",  # OrbStack, never opened yet
    "/usr/bin/docker",  # distro packages
)

BIN_ENV_VAR = "EMBEDDINGTON_DOCKER_BIN"


def find_docker_binaries(*, exists, home, env):
    """Every docker CLI on disk, most- to least-specific, for when `which` came back empty.

    Args:
        exists: callable(Path) -> bool (production: Path.exists).
        home: the user's home directory, used to resolve the "~" candidates.
        env: environment mapping; an explicit BIN_ENV_VAR override comes first.

    Returns:
        Every candidate that exists, deduplicated by resolved path (a symlink and its
        target are one binary). Empty means "we found nothing", which callers must
        render as a question, never as a suggested location.
    """
    home = Path(home)
    override = (env or {}).get(BIN_ENV_VAR, "").strip()
    candidates = ([override] if override else []) + list(CANDIDATE_PATHS)
    found, seen = [], set()
    for raw in candidates:
        # A stale override falls through to sensing rather than dead-ending the run.
        path = home / raw[2:] if raw.startswith("~/") else Path(raw)
        if not exists(path):
            continue
        try:
            key = path.resolve()
        except OSError:
            key = path
        if key not in seen:
            seen.add(key)
            found.append(path)
    return found


def find_docker_binary(*, exists, home, env):
    """The first docker CLI on disk, or None. See `find_docker_binaries`."""
    return next(iter(find_docker_binaries(exists=exists, home=home, env=env)), None)


# The ways on. `_way` chooses one, and `_WORDS` says it.
START = "start"  # docker is set to use it, it is on this computer, and it doesn't answer
SELECT = "select"  # one is here, and docker is set to use something else that doesn't answer
JOIN_GROUP = "join the group"  # it runs, and this user may not use it
ADD_TO_PATH = "add to path"  # the docker command is here, where this shell doesn't look
GET_COMMAND = "get the command"  # one is here that doesn't bring the docker command, which is gone
LOOK = "look"  # nothing is here for certain, and something points to one
INSTALL = "install"  # nothing is here, and nothing points to one
UNSURE = "unsure"  # docker's answer doesn't tell

_MAC = ("darwin", "macos")  # as `sys.platform` has it, and as `docker_ladder.detect_platform`


@dataclass(frozen=True)
class Setting:
    """What docker is set to use.

    Attributes:
        name: The runtime, a key of `RUNTIME_NAMES`; None when it is none that is known here.
        elsewhere: True for an address or a context that no runtime on this computer has.
        context: The docker context in use, when it is known.
        variables: Those of ``DOCKER_HOST`` and ``DOCKER_CONTEXT`` that are set, in the order in
            which they count; each of them beats ``docker context use``.
        default: True when nobody chose anything: docker asks its default socket.
        maybe: True when it can't be ruled out that this is somewhere, on or off this computer.
        address: Where Podman's socket is, when it is that.
    """

    name: str | None = None
    elsewhere: bool = False
    context: str | None = None
    variables: tuple[str, ...] = ()
    default: bool = False
    maybe: bool = False
    address: str = ""

    @property
    def variable(self):
        """The variable that decides, or None."""
        return self.variables[0] if self.variables else None

    @property
    def told(self):
        """Whether it could be told at all what docker is set to use."""
        return bool(self.name or self.elsewhere or self.default)

    @property
    def reaches(self):
        """The docker context that is in use, or None when that doesn't decide."""
        if self.variable:
            return None
        return self.context or (None if self.maybe else "default")

    @property
    def label(self):
        """What docker is set to use, as a noun phrase."""
        if self.variable == "DOCKER_HOST":
            whose = "Podman's address" if self.name == "podman" else "the address"
            return f"{whose} in DOCKER_HOST"
        if self.elsewhere or self.name is None:
            named = f"the context `{self.context}`" if self.context else "another address"
            return f"{named} from DOCKER_CONTEXT" if self.variable else named
        if self.name == "podman":
            return "Podman, where docker's own socket leads"
        return (
            "your own Docker without root" if self.name == "rootless" else runtime_name(self.name)
        )


@dataclass(frozen=True)
class Hint:
    """Something on this computer that points to a runtime, which may be gone.

    Attributes:
        name: The runtime, a key of `RUNTIME_NAMES`, or ``unknown``.
        sign: What points to it, as a noun phrase.
        context: The docker context it answers on, when it is known.
    """

    name: str
    sign: str
    context: str | None = None


@dataclass(frozen=True)
class Case:
    """Why the container runtime can't be used, and the way on.

    Attributes:
        way: `START`, `SELECT`, `JOIN_GROUP`, `ADD_TO_PATH`, `GET_COMMAND`, `LOOK`, `INSTALL` or
            `UNSURE`.
        platform: As for `case_of`.
        setting: What docker is set to use; None without a docker command.
        installed: The runtimes on this computer, those a person would use first in front.
        hints: What points to others.
        command: Where the docker command is, for `ADD_TO_PATH`.
        starts: How to start those whose way to start depends on what is on this computer.
        brew: Whether Homebrew is here, for what a Mac gets with it.
    """

    way: str
    platform: str = "linux"
    setting: Setting | None = None
    installed: tuple[str, ...] = ()
    hints: tuple[Hint, ...] = ()
    command: str | None = None
    starts: dict[str, str] = field(default_factory=dict)
    brew: bool = True

    @property
    def names(self):
        """The runtimes that the way is about, the first one first."""
        if self.way == LOOK or (self.way == INSTALL and self.setting is None):
            return tuple(hint.name for hint in self.hints)
        if self.way in (SELECT, GET_COMMAND, ADD_TO_PATH):
            return self.installed
        if self.way == START and self.setting is None:
            return tuple(n for n in self.installed if _brings_the_command(n, self.platform))
        if self.platform == "wsl2" and self.setting.name in _ON_WINDOWS:
            return tuple(n for n in self.installed if n in _ON_WINDOWS) or (self.setting.name,)
        return (self.setting.name,) if self.setting.name else ()

    @property
    def name(self):
        """The runtime that the way is about, or ``unknown`` when that can't be told."""
        names = [name for name in dict.fromkeys(self.names) if name]
        chosen = self.way == LOOK and self.setting and names[:1] == [self.setting.name]
        if names and (self.way == SELECT or chosen or len(names) == 1):
            return names[0]
        return "unknown"

    @property
    def others(self):
        """Runtimes that are here, that docker isn't set to use and that only a setting hides."""
        if self.setting is None or self.way in (SELECT, LOOK, INSTALL) or not self.setting.told:
            return ()
        return tuple(
            name for name in self.installed
            if name != self.setting.name and context_of(name, self.platform) != self.setting.reaches
        )  # fmt: skip

    @property
    def install(self):
        """What an install would set up: ``docker-engine``, ``orbstack`` or ``colima``."""
        if self.platform not in _MAC:
            return "docker-engine"
        return "colima" if self.way == GET_COMMAND else "orbstack"

    @property
    def install_first(self):
        """True when an install is the way on: the plan's default and the wizard's way."""
        return self.way in (INSTALL, GET_COMMAND)

    @property
    def windows(self):
        """True for a runtime on Windows, seen from WSL2: nothing here can start it."""
        on_windows = [name for name in self.names if name in _ON_WINDOWS]
        return self.platform == "wsl2" and self.way == START and bool(on_windows)

    @property
    def may_start_the_engine(self):
        """True when starting Docker Engine is what to try, here on this computer."""
        if self.platform in _MAC or self.setting is None or self.others:
            return False
        if self.way == LOOK and "`" not in self.starts.get("docker-engine", ""):
            return False  # nothing here is known to start it
        names = self.names or ("unknown",)
        ways = {START: "docker-engine", LOOK: "docker-engine", UNSURE: names[0]}
        engine = names[0] in ("docker-engine", "unknown")
        return engine and names == (ways.get(self.way),)

    @property
    def has_group(self):
        """True where the docker group decides who may use what docker is set to use."""
        podman = self.setting is not None and self.setting.name == "podman"
        return self.platform not in _MAC and not podman

    @property
    def says_more(self):
        """True when `words` can say more than that nothing answered."""
        return self.way != UNSURE or bool(self.others)


# What people call each runtime. ``unknown`` is a docker command that isn't known to belong
# to one of the others, so all that can be said about it is that it is docker.
RUNTIME_NAMES = {
    "orbstack": "OrbStack",
    "docker-desktop": "Docker Desktop",
    "colima": "Colima",
    "rancher-desktop": "Rancher Desktop",
    "docker-engine": "Docker Engine",
    "podman": "Podman",
    "rootless": "Docker without root",
    "unknown": "docker",
}


def runtime_name(name):
    """The name people know a runtime by, for display.

    Args:
        name: A `Runtime.name`, such as ``docker-desktop``.

    Returns:
        Its display name, or ``name`` itself for one not in `RUNTIME_NAMES`.
    """
    return RUNTIME_NAMES.get(name, name)


def _name_runtime(context, binary, platform, said=""):
    """Name a runtime by its context, then by where its binary lives, then by what it dialed."""
    ctx = (context or "").lower()
    if ctx.startswith("orbstack"):
        return "orbstack"
    if ctx.startswith("desktop"):
        return "docker-desktop"
    if ctx.startswith("colima"):
        return "colima"
    if ctx.startswith("rancher-desktop"):
        return "rancher-desktop"
    if ctx == "default" and platform in ("linux", "wsl2"):
        return "docker-engine"
    path = str(binary)
    if ".orbstack" in path or "OrbStack.app" in path:
        return "orbstack"
    if ".rd/" in path:
        return "rancher-desktop"
    if "Docker.app" in path or ".docker/bin" in path:
        return "docker-desktop"
    if platform in ("linux", "wsl2") and _ENGINE_SOCKET in said.lower():
        return "docker-engine"
    return "unknown"


# Where Docker Engine listens, as docker names it: under /run, or /var/run, which leads there.
_ENGINE_SOCKET = "/run/docker.sock"
_ENGINE_SOCKETS = ("/var/run/docker.sock", "/run/docker.sock")


def what_it_said(result):
    """What a failed docker command says about why, whichever stream that is on.

    The answer of `docker info` has the client's half on stdout, and Docker 20.10 may put the
    server's error there too, with only "errors pretty printing info" on stderr.

    Args:
        result: The RunResult.

    Returns:
        The lines of stdout that give a reason, then all of stderr.
    """
    reasons = [line.strip() for line in (result.out or "").splitlines() if says_why(line)]
    return "\n".join([*reasons, result.err or ""]).strip("\n")


def refuses_this_user(said):
    """Whether docker's own words are that it runs and this user may not use it.

    Only the socket the ``docker`` group opens counts, by its path: a denied config file, an
    ssh login that failed or somebody else's rootless socket is not fixed by joining the
    group. The words around the path differ between versions of docker.

    Args:
        said: What a failing `docker info` wrote to stderr.

    Returns:
        True when a line has both "permission denied" and that socket.
    """
    return any(
        "permission denied" in line and _ENGINE_SOCKET in line for line in said.lower().splitlines()
    )


# How docker says that nothing answered: since 29, before that, and through a proxy or ssh.
_NO_ANSWER = (
    "cannot connect to the docker daemon",
    "failed to connect to the docker api",
    "error during connect",
)
# What the stand-in for docker says that Docker Desktop puts on Windows' own PATH.
_NOT_IN_WSL = "could not be found in this wsl"
_ADDRESS = re.compile(r"\b(unix|tcp|ssh|npipe|https?|fd)://[^\s;,\"']*[^\s;,\"'.:]")
_APPS = {
    "orbstack": "OrbStack.app",
    "docker-desktop": "Docker.app",
    "rancher-desktop": "Rancher Desktop.app",
}
_COLIMA = ("/opt/homebrew/bin/colima", "/usr/local/bin/colima", "/opt/local/bin/colima")
_ENGINE_FILES = (
    "/usr/bin/dockerd",
    "/usr/sbin/dockerd",
    "/usr/local/bin/dockerd",
    "/snap/docker/current/bin/dockerd",
)
# What starts a Docker without root, in the home folder.
_OWN_SERVICE = ".config/systemd/user/docker.service"
# What starts the engine. It can be left behind, and then starting it does nothing. (`apt remove`
# leaves /etc/init.d/docker, which therefore isn't even a hint.)
_ENGINE_SERVICES = (
    "/lib/systemd/system/docker.service",
    "/usr/lib/systemd/system/docker.service",
    "/etc/systemd/system/docker.service",
)
# The runtimes on Windows as WSL2 sees them: what each mounts into a distribution, where Windows
# has it, and what the path of its docker command has in it, on whichever drive and mount it is.
_ON_WINDOWS = {
    "docker-desktop": (
        "/mnt/wsl/docker-desktop",
        "/mnt/c/Program Files/Docker/Docker",
        re.compile(r"/(docker[ -]?desktop|docker/docker)/", re.IGNORECASE),
    ),
    "rancher-desktop": (
        "/mnt/wsl/rancher-desktop",
        "/mnt/c/Program Files/Rancher Desktop",
        re.compile(r"/rancher[ -]?desktop/", re.IGNORECASE),
    ),
}
_A_WINDOWS_DRIVE = re.compile(r"^/(mnt/)?[a-z]/")
# Where a docker command is on WSL2. A link there that leads nowhere is found by no `which`.
_COMMANDS_IN_WSL = ("/usr/bin/docker", "/usr/local/bin/docker")
# The context that each runtime answers on, for `docker context use`.
_CONTEXTS = {
    "orbstack": "orbstack",
    "docker-desktop": "desktop-linux",
    "colima": "colima",
    "rancher-desktop": "rancher-desktop",
    "docker-engine": "default",
    "rootless": "rootless",
}


def _brings_the_command(name, platform):
    """Whether a runtime puts the docker command in place when it is opened."""
    # Docker Desktop on Linux wants the command from a package.
    return name in ("orbstack", "rancher-desktop") or (
        name == "docker-desktop" and platform != "linux"
    )


def context_of(name, platform):
    """The docker context that a runtime answers on, or None for one that has none.

    Args:
        name: A key of `RUNTIME_NAMES`.
        platform: As for `case_of`.

    Returns:
        The name. In WSL2 the runtimes on Windows answer on the default one.
    """
    if platform == "wsl2" and name in _ON_WINDOWS:
        return "default"
    return _CONTEXTS.get(name)


# --- what is on this computer ---------------------------------------------------------------


def _leads_to(path):
    """Where a command really is, also when its link leads nowhere now."""
    return os.path.realpath(path)


def _in_a_subfolder(folder, app):
    """Whether an app is one folder deeper than where apps go, as somebody sorted them."""
    try:
        return any((entry / app).exists() for entry in Path(folder).iterdir())
    except OSError:
        return False


def _app_folders(home, env):
    """Where apps go on a Mac, with the folder that Homebrew was told to put them in."""
    folders = [Path("/Applications"), Path(home) / "Applications"]
    try:
        options = shlex.split((env or {}).get("HOMEBREW_CASK_OPTS", ""))
    except ValueError:  # a quote that isn't closed
        options = []
    for option, following in zip(options, [*options[1:], ""], strict=False):
        told = following if option == "--appdir" else option.removeprefix("--appdir=")
        if told and option.startswith("--appdir"):
            folders.append(Path(home) / told[2:] if told.startswith("~/") else Path(told))
    return folders


@dataclass(frozen=True)
class _Computer:
    """How to look at a computer; see `case_of`."""

    platform: str
    which: object
    exists: object
    home: Path
    env: dict

    def has(self, *files):
        """Whether any of these files is there."""
        return any(self.exists(Path(file)) for file in files)

    def runtime_dir(self):
        """Where the sockets of this user's own programs are, on Linux."""
        return self.env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"

    def commands(self):
        """Where every docker command leads, on the PATH or not."""
        on_path = self.which("docker")
        found = find_docker_binaries(exists=self.exists, home=self.home, env=self.env)
        return [_leads_to(str(path)) for path in ([on_path] if on_path else []) + found]


def _on_windows(pc, binary=None):
    """The runtimes on Windows that WSL2 can see: by the docker command, else by their folders."""
    if pc.platform != "wsl2":
        return []
    binary = binary or pc.which("docker")
    leads = [_leads_to(str(command)) for command in ([binary] if binary else _COMMANDS_IN_WSL)]
    by_command = [name for name, (*_, path) in _ON_WINDOWS.items() if any(map(path.search, leads))]
    if by_command:
        return by_command
    for place in (0, 1):  # what is mounted now says more than what is installed
        found = [name for name, places in _ON_WINDOWS.items() if pc.has(places[place])]
        if found:
            return found
    return []


def _own_program(pc):
    """The program that starts a Docker without root, or None. It needs a dockerd."""
    name = "dockerd-rootless.sh"
    if not (pc.which("dockerd") or pc.has(pc.home / "bin/dockerd", *_ENGINE_FILES)):
        return None
    if pc.which(name):
        return name
    at_home = pc.home / "bin" / name
    return str(at_home) if pc.has(at_home) else None


def _has_the_engine(pc):
    """Whether Docker Engine is here. The one in a home folder is Docker without root's."""
    path = pc.which("dockerd")
    if pc.has(*_ENGINE_FILES) or path in _ENGINE_FILES:
        return True
    if not path:
        return False
    folder = Path(path).parent
    return pc.home not in folder.parents and not pc.has(folder / "dockerd-rootless.sh")


def _is_installed(pc, name, binary=None):
    """Whether a runtime is on this computer, by its files."""
    if name == "colima":
        return bool(pc.which("colima")) or pc.has(*_COLIMA)
    if pc.platform in _MAC:
        if name not in _APPS:
            return False
        app = _APPS[name]
        return (
            (name == "orbstack" and bool(pc.which("orbctl")))  # Homebrew links it into the app
            or any(f"/{app}/" in command for command in pc.commands())
            or any(
                pc.exists(folder / app) or _in_a_subfolder(folder, app)
                for folder in _app_folders(pc.home, pc.env)
            )
        )
    if name == "docker-engine":
        return _has_the_engine(pc)
    if name == "rootless":  # it makes its socket when it starts
        # The engine's package has the program too, for whoever wants to set it up.
        set_up = pc.has(pc.home / _OWN_SERVICE) or not _has_the_engine(pc)
        program = _own_program(pc) is not None
        return (program and set_up) or pc.has(f"{pc.runtime_dir()}/docker.sock")
    if pc.platform == "wsl2":
        return name in _on_windows(pc, binary)
    return name in ("docker-desktop", "rancher-desktop") and pc.has(f"/opt/{name}")


def _installed(pc, binary=None):
    """The runtimes on this computer, those a person would use first in front."""
    return tuple(name for name in _CONTEXTS if _is_installed(pc, name, binary))


def _can_be_ruled_out(platform, name):
    """Whether not finding a runtime means that it isn't here."""
    if platform in _MAC:
        return name in _CONTEXTS
    return name == "docker-engine" or (name == "docker-desktop" and platform == "linux")


def _hints(pc, contexts, installed):
    """What points to runtimes that aren't known to be here.

    Args:
        pc: The `_Computer`.
        contexts: ``[(name, current)]``, or None when docker didn't list them in time.
        installed: The answer of `_installed`.
    """
    found = []

    def add(name, sign, context=None):
        if name not in installed and name not in [hint.name for hint in found if name != "unknown"]:
            found.append(Hint(name, sign, context or context_of(name, pc.platform)))

    if contexts is None:
        add("unknown", "docker, which didn't list its contexts in time")
    listed = [name for name, _current in contexts or ()]
    if pc.platform not in _MAC:
        if "rootless" in listed or pc.has(pc.home / _OWN_SERVICE):
            add("rootless", "a Docker without root, of your own user")
        if pc.has(*_ENGINE_SOCKETS) and "podman" not in _leads_to(_ENGINE_SOCKETS[0]):
            add("docker-engine", "the socket of Docker Engine")
        elif pc.has(*_ENGINE_SERVICES):
            add("docker-engine", "the service file of Docker Engine")
    for context in listed:
        name = _name_runtime(context, "", pc.platform)
        if context not in ("default", "rootless") and not _can_be_ruled_out(pc.platform, name):
            add(name, f"the context `{context}`", context)
    for name, folder in (("rancher-desktop", ".rd"), ("docker-desktop", ".docker/desktop")):
        if pc.has(pc.home / folder):
            add(name, f"a folder of {runtime_name(name)}, ~/{folder}")
    if pc.which("podman"):
        add("podman", "Podman, which embeddington can't use by itself")
    for command in pc.commands():
        drive = pc.platform == "wsl2" and _A_WINDOWS_DRIVE.search(command)
        if (".app/" in command or drive) and not installed:
            whose = "Windows" if drive else "an app"
            add("unknown", f"your docker command, which belongs to {whose}: {command}")
    return tuple(found)


def _starts(pc, setting, reply, installed):
    """How to start those for which that depends on what is here; see `Case.starts`.

    A command is named only when what it starts was seen.
    """
    starts = {"docker-engine": "Start Docker Engine"}
    if "docker-engine" in installed or pc.has(*_ENGINE_SERVICES):
        starts["docker-engine"] += f" with {START_ENGINE}"
    if pc.has(pc.home / _OWN_SERVICE):
        starts["rootless"] = (
            "Start your own Docker without root with `systemctl --user start docker`"
        )
    elif program := _own_program(pc):
        starts["rootless"] = f"Start your own Docker without root with `{program}`"
    if not pc.which("podman"):
        return starts
    set_it = (
        "start its own socket for your user with `systemctl --user start podman.socket`, and set "
        "DOCKER_HOST to that socket"
    )
    if pc.platform in _MAC:
        set_it = (
            "start it with `podman machine start`, and set DOCKER_HOST to the address that it shows"
        )
    starts["podman"] = f"If docker should use Podman, {set_it}"
    if setting and setting.name == "podman" and reply != "refused":
        user = setting.address.startswith("/run/user/")
        starts["podman"] = "Start Podman's socket with " + (
            "`systemctl --user start podman.socket`"
            if user
            else "`sudo systemctl start podman.socket`"
        )
        if pc.platform in _MAC:
            starts["podman"] = "Start Podman with `podman machine start`"
    return starts


# --- what docker is set to use, and how that answered ----------------------------------------


def says_why(said):
    """Whether these are words that give a reason, as `docker info` has them."""
    low = said.lower()
    return "permission denied" in low or any(words in low for words in (*_NO_ANSWER, _NOT_IN_WSL))


def _setting(pc, said, contexts, binary=None):
    """What docker is set to use, by its environment, its context and the address it tried."""
    host = pc.env.get("DOCKER_HOST", "").strip()
    named = pc.env.get("DOCKER_CONTEXT", "").strip()
    variables = tuple(name for name in ("DOCKER_HOST", "DOCKER_CONTEXT") if pc.env.get(name))
    current = next((name for name, current in contexts or () if current), None)
    context = None if host else named or current
    tried = _ADDRESS.search(said) if says_why(said) else None  # its own words come first
    address = host or (tried.group(0) if tried else "")
    chosen = {"context": context, "variables": variables}

    default = not host and context in (None, "default")
    socket = address.removeprefix("unix://")
    at_engine = socket in _ENGINE_SOCKETS
    leads = _leads_to(socket) if at_engine else socket
    if "podman" in leads:
        return Setting("podman", maybe=True, default=default, address=leads, **chosen)
    if context == "rootless" or "/run/user/" in address:
        return Setting("rootless", maybe=True, **chosen)
    if address and not address.startswith("unix://"):
        return Setting(elsewhere=True, maybe=True, **chosen)
    name = _name_runtime(context, "", pc.platform)
    if name == "docker-engine" and address and not at_engine:
        name = "unknown"  # the default context, with an address from somewhere else
    if name == "unknown":
        for part in ("orbstack", "colima", "rd", "docker"):
            if f"/.{part}/" in address:
                name = {"rd": "rancher-desktop", "docker": "docker-desktop"}.get(part, part)
    if name == "unknown" and at_engine and pc.platform not in _MAC:
        name = "docker-engine"
    if name == "docker-engine":
        name = _engine_or_windows(pc, binary)
        return Setting(name, default=default, **chosen)
    if name != "unknown":
        return Setting(name, maybe=not _can_be_ruled_out(pc.platform, name), **chosen)
    if at_engine:  # on a Mac, a link that a runtime makes when it starts
        return Setting(default=default, **chosen)
    if address or context not in (None, "default"):
        return Setting(elsewhere=True, maybe=True, **chosen)
    return Setting(**chosen)


def _engine_or_windows(pc, binary):
    """Whose the engine's socket is: in WSL2 the runtimes on Windows answer on it too."""
    windows = _on_windows(pc, binary)
    if not windows or (_is_installed(pc, "docker-engine") and not _leads_to_windows(pc, binary)):
        return "docker-engine"
    return windows[0]


def name_of(context, binary, said="", *, platform, which, exists):
    """What a docker command and one of its contexts reach, as a key of `RUNTIME_NAMES`.

    Args:
        context: The docker context, or None.
        binary: The docker command.
        said: What it said when it failed.
        platform, which, exists: As for `case_of`.

    Returns:
        The name; ``unknown`` when that can't be told.
    """
    name = _name_runtime(context, binary, platform, said)
    if name != "docker-engine" or platform != "wsl2":
        return name
    return _engine_or_windows(_Computer(platform, which, exists, Path("/"), {}), binary)


def orbstack_is_here(*, which, exists, home, env):
    """Whether OrbStack is on this Mac, by its files.

    Args:
        which, exists, home, env: As for `case_of`.

    Returns:
        True when it is.
    """
    return _is_installed(_Computer("macos", which, exists, Path(home), env or {}), "orbstack")


def is_gone(case, name):
    """Whether a runtime that docker still has a context for isn't on this computer any more.

    Args:
        case: The `Case`.
        name: The runtime; ``unknown`` for a docker command that has none of these names.

    Returns:
        True only when that is certain.
    """
    if name == "unknown":
        return case.way == INSTALL
    absent = name not in case.installed and name not in [hint.name for hint in case.hints]
    return absent and _can_be_ruled_out(case.platform, name)


def _leads_to_windows(pc, binary):
    command = _leads_to(str(binary or pc.which("docker") or ""))
    return any(path.search(command) for *_, path in _ON_WINDOWS.values())


# --- the way on ------------------------------------------------------------------------------


def _way(platform, here, setting, reply, installed, hints):
    """The way on, from the answers alone.

    Args:
        platform: As for `case_of`.
        here: Whether there is a docker command.
        setting: The `Setting`, or None without a docker command.
        reply: ``down``, ``late``, ``refused`` or ``unclear``.
        installed: The names of the runtimes that are here.
        hints: The `Hint` for each that may be.
    """
    if not here:
        # Starting a runtime helps only when that also brings the command.
        if any(_brings_the_command(name, platform) for name in installed):
            return START
        if installed:
            return GET_COMMAND
        app = any(_brings_the_command(hint.name, platform) for hint in hints)
        return LOOK if app else INSTALL
    if reply == "refused" and setting.name != "podman":  # only root may use the system's Podman
        return JOIN_GROUP
    if platform == "wsl2" and setting.name in _ON_WINDOWS and setting.name in installed:
        return START
    if not setting.told or (reply in ("late", "unclear") and not setting.elsewhere):
        return UNSURE
    if setting.name in installed:
        return START
    if setting.name in ("rootless", "podman") and any(h.name == setting.name for h in hints):
        return LOOK  # a person's own choice, of which something is here
    if installed:
        return SELECT
    if setting.maybe or hints:
        return LOOK
    return INSTALL


def case_of(
    said, *, platform, which, exists, home, env=None, rc=1, binary=None, contexts=lambda: ()
):  # fmt: skip
    """Why docker didn't do what it was asked, and the way on. Reads files, runs nothing itself.

    Args:
        said: What a docker command said (`what_it_said`).
        platform: "darwin" or "macos", "wsl2" or "linux".
        which: shutil.which-compatible.
        exists: callable(Path) -> bool.
        home: The home directory.
        env: The environment: DOCKER_HOST, DOCKER_CONTEXT, and where Homebrew puts apps.
        rc: The command's exit code: 127 without a docker command, `RC_TIMEOUT` when it didn't
            answer in time.
        binary: The docker command that was used, when it is known.
        contexts: ``() -> [(name, current)]``, docker's contexts, or None when it doesn't say in
            time. Only called when there is a docker command.

    Returns:
        The `Case`.
    """
    pc = _Computer(platform, which, exists, Path(home), env or {})
    low = said.lower()
    stand_in = platform == "wsl2" and _NOT_IN_WSL in low
    here = not (stand_in or rc == 127 or "command not found: docker" in low)
    installed = _installed(pc, binary)
    if stand_in and "docker-desktop" not in installed:
        installed = ("docker-desktop", *installed)
    if not here and not stand_in:
        off_path = find_docker_binaries(exists=exists, home=home, env=env)
        if off_path:
            return Case(ADD_TO_PATH, platform, None, installed, command=str(off_path[0]))
    listed = contexts() if here else ()
    hints = _hints(pc, listed, installed)
    setting = _setting(pc, said, listed, binary) if here else None
    if platform not in _MAC and refuses_this_user(said):
        reply = "refused"  # so it runs, wherever its files are
        if setting and setting.name != "podman":
            installed = tuple(dict.fromkeys((setting.name or "docker-engine", *installed)))
    elif rc == RC_TIMEOUT:
        reply = "late"
    elif setting and setting.name == "podman" and "permission denied" in low:
        reply = "refused"
    else:
        reply = "down" if any(words in low for words in _NO_ANSWER) else "unclear"
    way = _way(platform, here, setting, reply, installed, hints)
    if way == LOOK and here and setting.maybe:
        own = None if setting.variable == "DOCKER_HOST" else setting.context
        sign = f"{setting.label}, which docker is set to use"
        rest = [h for h in hints if h.name != setting.name and (own is None or h.context != own)]
        hints = (Hint(setting.name or "unknown", sign, own), *rest)
    if way == LOOK and not here:
        hints = tuple(hint for hint in hints if _brings_the_command(hint.name, platform))
    starts = _starts(pc, setting, reply, installed)
    brew = bool(which("brew"))
    return Case(way, platform, setting, installed, hints, starts=starts, brew=brew)


# --- what a person is told -------------------------------------------------------------------

# Puts a user in the group that may use Docker on Linux; the user's name comes last.
JOIN = ("sudo", "usermod", "-aG", "docker")
# What is wrong when Docker runs and doesn't let this user in. EMB-21 says it here, and an
# approved install of Docker Engine ends in the same words (`installer.engine.appliers`).
REFUSES = "Docker is running, but it refuses your user: only the docker group may use it."
# How to start Docker Engine by hand, with systemd and without (WSL2 often has none).
START_ENGINE = "`sudo systemctl start docker` (or `sudo service docker start`)"


def group_fix(*, joined=False):
    """How a user gets into the docker group, for a Docker that `REFUSES` them.

    Args:
        joined: True when `JOIN` has just been run, so it isn't asked for.

    Returns:
        The sentences. They end with why it can seem not to have worked: a group counts for
        what is started after the next login.
    """
    join = f"Add your user to the group: `{' '.join(JOIN)} $USER`. "
    return (
        ("" if joined else join)
        + "The group counts only after you log out and back in (or run `newgrp docker`, for that "
        "one terminal). A program that is open already, such as an AI assistant, has to be "
        "started again too."
    )


_START = {
    "orbstack": "Open OrbStack",
    "docker-desktop": "Open Docker Desktop",
    "rancher-desktop": "Open Rancher Desktop",
    "colima": "Start Colima with `colima start`",
    "rootless": "Start your own Docker without root",
}
_ENGINE_GUIDE = "https://docs.docker.com/engine/install/"
_INTEGRATION = "check that its settings have WSL integration turned on for this distribution"


def _start(case, name):
    if name in case.starts:
        return case.starts[name]
    if case.platform == "wsl2" and name in _ON_WINDOWS:
        return f"{_START[name]} on Windows, and {_INTEGRATION}"
    return _START.get(name, "Start the one that belongs to it, on whichever computer that is")


def _low(sentence):
    return sentence[0].lower() + sentence[1:]


def _or(ways):
    """Several ways, as sentences: the first one, then each other one with "Or"."""
    first, *others = dict.fromkeys(ways)
    return ". Or ".join([first, *map(_low, others)])


def _select(case, context):
    """How to have docker use a context, or "" when it is set to it already."""
    setting = case.setting
    if setting is None or context is None or context == setting.context:
        return ""
    use = f"`docker context use {context}`"
    if setting.variables:
        return f"{_unset(setting)}, and run {use}"
    return "" if context == setting.reaches else f"select it with {use}"


def _unset(setting):
    them = "it" if len(setting.variables) == 1 else "them"
    return f"unset {' and '.join(setting.variables)}, also where your shell sets {them}"


def how_to_select(case, context):
    """How to have docker use a runtime that is known to run.

    Args:
        case: The `Case`.
        context: The docker context it answers on.

    Returns:
        A clause, or "" when the setting isn't what is in the way.
    """
    return _select(case, context)


def _install_one(case, instead_of=()):
    """An install, with what else docker needs to use it, as a clause.

    `instead_of` names the runtimes that the person doesn't want to use any more.
    """
    others = [name for name in case.installed if name not in instead_of]
    if others and case.setting:  # it needs no install
        return _low(_or(_go_to(case, name) for name in others))
    if case.platform in _MAC:
        what = "install OrbStack, Docker Desktop or Colima"
        # Each of them selects its own context when it starts.
        variables = case.setting is not None and case.setting.variables
        return f"{what}, and {_unset(case.setting)}" if variables else what
    after = _select(case, "default")
    return f"install Docker Engine ({_ENGINE_GUIDE})" + (f", and {after}" if after else "")


def _go_to(case, name):
    """The way to a runtime that is here while docker is set to use another."""
    select = _select(case, context_of(name, case.platform))
    return f"{_start(case, name)}, unless it runs already" + (select and f", and {select}")


def _or_select(case):
    """The way to a runtime that is running while docker is set to use another."""
    ways = [(name, _select(case, context_of(name, case.platform))) for name in case.others]
    return "".join(
        f" If {runtime_name(name)} is the one that runs, {select}."
        for name, select in ways
        if select  # docker is set to use its context already
    )


def _say_start(case):
    names = case.names
    called = " or ".join(runtime_name(name) for name in names)
    todo = _or(_start(case, name) for name in names) + "."
    if not case.windows:
        what = f"{called} is installed, but it doesn't answer."
        return what, todo + _or_select(case)
    if "docker-engine" not in case.installed:
        todo += f" If you don't use it any more, {_install_one(case, instead_of=names)}."
    return f"{called} on Windows doesn't answer here.", todo + _or_select(case)


def _say_select(case):
    setting = case.setting
    there = "doesn't answer"
    if setting.name and not setting.maybe and setting.variable != "DOCKER_HOST":
        there = "wasn't found on this computer"
    what = f"docker uses {setting.label}, which {there}"
    if setting.name is None and not setting.elsewhere:
        what = "docker uses its default address, where nothing answers"
    here = " and ".join(runtime_name(name) for name in case.installed)
    todo = _or(_go_to(case, name) for name in case.installed) + "."
    if setting.maybe:
        own = _start(case, setting.name) if setting.name else "Start that one"
        todo += f" If you want to go on with {setting.label} instead, {_low(own)}."
    return f"{what}. {here} {'is' if len(case.installed) == 1 else 'are'} here.", todo


def _say_join(case):
    return REFUSES, group_fix() + _or_select(case)


def _say_path(case):
    folder = Path(case.command).parent
    todo = f"Add {folder} to your PATH, and open a new terminal."
    if ".app/" in case.command:
        todo = (
            f"Open the app once, which puts the command in place. If it still isn't found: {todo}"
        )
    return f"The docker command is at {case.command}, where this shell doesn't look.", todo


def _say_command(case):
    here = " and ".join(runtime_name(name) for name in case.installed)
    what = f"The docker command is missing. {here} alone doesn't bring it."
    if case.platform in _MAC:
        brew = "`brew install docker docker-compose docker-buildx`, and start Colima"
        first = f"Get it with {brew}"
        if not case.brew:
            first = f"Install Homebrew (https://brew.sh), get the command with {brew}"
        return what, f"{first} with `colima start`."
    return what, f"Install the package of Docker Engine, which brings it ({_ENGINE_GUIDE})."


def _say_look(case):
    signs = ", and ".join(hint.sign for hint in case.hints)
    ways = []
    for hint in case.hints:
        select = _select(case, hint.context)
        ways.append(_start(case, hint.name) + (f", and {select}" if select else ""))
    todo = _or(ways)
    return (
        f"No container runtime answered, but something here points to one: {signs}.",
        f"{todo}. If you don't use that for docker any more, {_install_one(case)}.",
    )


def _say_install(case):
    todo = _install_one(case)
    todo = f"{todo[0].upper()}{todo[1:]}. If you have one somewhere else, start it."
    if case.setting is None:
        signs = " and ".join(hint.sign for hint in case.hints)
        if signs:
            return f"There is no docker command, and this alone doesn't bring one: {signs}.", todo
        return "No container runtime was found.", "Install one, or start the one you have."
    if case.setting.name in (None, "docker-engine"):
        what = "The docker command is here, but no container runtime was found behind it."
        return what, todo
    there = "wasn't found on this computer"
    if case.setting.variable == "DOCKER_HOST":
        there = "belongs to a runtime that wasn't found on this computer"
    return f"docker uses {case.setting.label}, which {there}.", todo


def _say_unsure(case):
    return (
        "The container runtime didn't answer.",
        "Start your container runtime, or restart it if it is running." + _or_select(case),
    )


_WORDS = {
    START: _say_start,
    SELECT: _say_select,
    JOIN_GROUP: _say_join,
    ADD_TO_PATH: _say_path,
    GET_COMMAND: _say_command,
    LOOK: _say_look,
    INSTALL: _say_install,
    UNSURE: _say_unsure,
}


def words(case):
    """Say why the container runtime can't be used, and what to do about it.

    Args:
        case: The `Case`.

    Returns:
        ``(what is wrong, what to do)``, in whole sentences. What comes after that, such as
        running the same command again, is the caller's to say. Where the case isn't certain,
        both hold for a runtime that is stopped and for one that is busy or somewhere else.
    """
    return _WORDS[case.way](case)


def advice(case, then):
    """`words`, with what to do afterwards.

    Args:
        case: The `Case`.
        then: What to do once it answers, such as "run `embeddington start`".

    Returns:
        ``(what is wrong, what to do)``.
    """
    what, todo = words(case)
    return what, f"{todo} Then {then}."
