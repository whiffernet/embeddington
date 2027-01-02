"""Draw the README's install walkthrough from the real installer, on a simulated Mac.

The pictures in docs/images/ are what ``embeddington-setup`` prints during a first install,
and what ``embeddington status`` prints after it. They are not mock-ups: this script runs
``installer.cli.main`` (the wizard itself) and ``installer.status``, and records what they
print with Rich. Only the machine is simulated, as "the demo machine":

- a Mac: home ``/Users/you``, the clone at ``/Users/you/embeddington``, the default state
  dir, and ``~/.local/bin`` already on PATH;
- Docker running, Claude Code installed, Claude Desktop installed; every step succeeds;
- every command the wizard would run gets a scripted answer, so nothing is run;
- the release index is the published one, over the releases docs/release-counts.json
  measures; the person presses Enter at the picker, taking its default, every release;
- each add steps through the wizard's real narrated ops in the real add's order, but
  nothing is downloaded;
- fixed versions and clocks, so a re-run draws the same pictures, byte for byte.

Usage, from the repo root::

    python scripts/readme_shots.py            # (re)writes docs/images/install-*.svg, app-home.svg
    python scripts/readme_shots.py --out DIR  # writes them to DIR instead

tests/test_readme_shots.py runs this and fails when the wizard's words no longer match the
committed pictures; the first command above brings them back in line.

Nothing on the machine running this is touched: no state dir, no ``~/.local/bin``, no shell
profile, no Claude or Claude Desktop config, no subprocess, no network. The wizard reaches
the world through its step functions, which are injected here (the seam
tests/installer/test_cli.py uses). The few places that look at the machine directly are
answered by the demo machine for the length of the run; ``demo_machine()`` lists them.

The pictures do not use Rich's web fonts: Rich's SVG names Fira Code on a CDN, and these
files keep only the local font and the monospace fallback, so they fetch nothing.
"""

import argparse
import contextlib
import functools
import io
import json
import os
import pwd
import re
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

_ROOT = Path(__file__).resolve().parents[1]
# Draw THIS checkout's installer, whatever else the environment has installed.
for _path in (str(_ROOT / "src"), str(_ROOT)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

from rich.console import Console  # noqa: E402

from consumer import state_paths  # noqa: E402
from consumer.releases import add as release_add  # noqa: E402
from consumer.releases.add import AddOps  # noqa: E402
from consumer.releases.index import parse_index  # noqa: E402
from installer import (  # noqa: E402
    background,  # noqa: E402
    claude_step,
    cli,
    cron,
    desktop,
    docker_ladder,
    import_step,
    mcp_clients,
    mcp_env,
    path_shim,
    pending_adds,
    preflight,
    stack,
    status,
    update_record,
    windows_claude,
)
from installer.engine import history  # noqa: E402
from installer.engine.release_changes import Wiring  # noqa: E402
from installer.runner import RunResult  # noqa: E402
from installer.state import InstallState  # noqa: E402

DEFAULT_OUT = _ROOT / "docs" / "images"
WIDTH = 96

# --- the demo machine -------------------------------------------------------------------
HOME = Path("/Users/you")
CLONE = HOME / "embeddington"
ENV = {
    "HOME": str(HOME),
    "SHELL": "/bin/zsh",
    # ~/.local/bin is where Claude Code's own installer puts `claude`, so it is on PATH.
    "PATH": f"{HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin",
}
WHICH = {"claude": f"{HOME}/.local/bin/claude", "docker": "/usr/local/bin/docker"}
# Files that exist on the demo machine, for the checks that look before they leap.
FILES = {"/Applications/Claude.app", str(mcp_env.mcp_python(CLONE)), WHICH["claude"]}
PYTHON = (3, 13, 1)
DISK_FREE_GB = 212
VERSION = "v0.15.0"
# Each release's counts, as measured on real data: the README's "By the numbers" table is
# pinned to the same file, so the pictures and the table can't drift apart.
RELEASE_COUNTS = json.loads((_ROOT / "docs" / "release-counts.json").read_text(encoding="utf-8"))[
    "releases"
]
# What the release index (releases.json on the `releases` GitHub release) says of each
# release beyond its name, its label included, newest first. The names must be the measured
# ones (`draw` checks).
INDEX_ENTRIES = {
    "brazil": {
        "label": "Brazil",
        "status": "current",
        "baseline_size_bytes": 628_090_435,
        "disk_estimate_bytes": 2_512_361_740,
    },
    "australia": {
        "label": "Australia",
        "status": "frozen",
        "frozen_on": "2026-12-05",
        "baseline_size_bytes": 609_237_634,
        "disk_estimate_bytes": 2_436_950_536,
    },
    "zurich": {
        "label": "Zurich",
        "status": "frozen",
        "frozen_on": "2026-09-27",
        "baseline_size_bytes": 498_459_155,
        "disk_estimate_bytes": 1_993_836_620,
    },
}
RELEASE_INDEX = parse_index(
    {
        "schema_version": "1.0",
        "current": "brazil",
        "releases": [
            {"name": name, "feed_tag": f"feed-{name}", **entry}
            for name, entry in INDEX_ENTRIES.items()
        ],
    }
)
# A feed's two baseline assets, as each feed's manifest names them.
QDRANT_ASSET, ARANGO_ASSET = "{tag}.qdrant.jsonl.zst", "arango-dump.tar.zst"
# The stores once all three releases are in. Vectors are per release, so they add up. An
# entity two releases share is stored once, so the entities are fewer than the sum: this is
# the count measured with all three in one store (the README's "about 512,000").
POINTS = sum(counts["points"] for counts in RELEASE_COUNTS.values())
ENTITIES = 512_463
INSTALLED_AT = datetime(2026, 12, 4, 17, 42, 10, tzinfo=timezone.utc)
DESKTOP_SEEN = INSTALLED_AT + timedelta(seconds=40)
CODE_SEEN = INSTALLED_AT + timedelta(minutes=23, seconds=21)
# "Later that day", for `embeddington status`: its times read relative to this clock, so
# the picture says "connected 25 min ago" whenever it is drawn.
DEMO_NOW = INSTALLED_AT + timedelta(minutes=25, seconds=50)

FRESH_MAC = InstallState(False, False, False, False, False, False)
UP_AND_RUNNING = InstallState(
    True,
    True,
    True,
    True,
    True,
    True,
    mcp_password_resolvable=True,
    mcp_registered=True,
    services=frozenset({"qdrant", "arango", "embed"}),
    services_known=True,
    stores_read=True,
)

# `docker compose up -d --build` streams Docker's own output straight to the terminal, and
# it differs by Docker version and by what is already downloaded. The picture doesn't make
# it up: it says what goes there.
COMPOSE_ELISION = "… Docker's own output: downloads, the embedder build, containers starting …"

# The wizard's release picker: the person presses Enter, taking the default, All three.
PICKER_PROMPT = "Which releases?"

# Claude Desktop's connection wait reads Enter on a background thread. The person presses
# it when the wizard asks, which is when this line reaches the screen. The wait for it is
# bounded: if the wording changes, the run still ends, and the drift test reports it.
ENTER_PROMPT = "Press Enter to continue."
ENTER_TIMEOUT = 5

# The person answers a handful of prompts (6 in this run). If the picker's wording changes,
# the keyboard no longer sees PICKER_PROMPT and answers "y", which the picker rejects and
# asks again, forever; the answers are bounded, as ENTER_TIMEOUT bounds the Enter wait.
MAX_ANSWERS = 50

# Variables removed for the run. The state-dir ones would move the receipt's paths off the
# demo machine; the rest change how Rich draws (terminal or not, colour, width).
_UNSET = (
    "EMBEDDINGTON_HOME",
    "XDG_DATA_HOME",
    "FORCE_COLOR",
    "NO_COLOR",
    "TTY_COMPATIBLE",
    "TTY_INTERACTIVE",
    "COLUMNS",
)

_REMOTE_FONT = re.compile(r',\s*url\("https?://[^"]*"\)\s*format\("[^"]*"\)')


class DemoError(RuntimeError):
    """The wizard did something the demo machine has no answer for."""


def _ok(out=""):
    return RunResult(0, out, "")


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC
_guard = SimpleNamespace(out=None, violations=[])


def _audit(event, args):
    """The audit hook: while a run is guarded, refuse anything that could reach the machine.

    Refused: opening a file for writing, or creating a directory, outside the output
    folder; starting a subprocess; connecting a socket. Each refusal is raised as
    DemoError and recorded, so code that catches everything still can't hide one.
    """
    out = _guard.out
    if out is None:
        return
    what = None
    if event == "open":
        path, mode, flags = args[0], args[1], args[2]
        writing = bool(flags & _WRITE_FLAGS) if isinstance(flags, int) else False
        writing = writing or (isinstance(mode, str) and any(c in mode for c in "wax+"))
        if writing and _outside(path, out):
            what = f"opened {path} for writing outside {out}"
    elif event == "os.mkdir":
        if _outside(args[0], out):
            what = f"created the directory {args[0]} outside {out}"
    elif event == "subprocess.Popen":
        what = f"started a subprocess: {args[1]}"
    elif event == "socket.connect":
        what = f"connected to {args[1]}"
    if what:
        _guard.violations.append(what)
        raise DemoError(f"the demo run {what}")


def _outside(path, out):
    """Whether a path an audit event names is somewhere other than under ``out``."""
    if isinstance(path, int):  # a file descriptor opened elsewhere: nothing to judge
        return False
    try:
        return not Path(os.path.abspath(os.fsdecode(path))).is_relative_to(out)
    except (TypeError, ValueError):
        return True


sys.addaudithook(_audit)


@contextlib.contextmanager
def guarded(out):
    """For the length of the block, refuse any write outside ``out``, subprocess or connection.

    Args:
        out: the folder the pictures may be written into.

    Yields:
        None. What was refused is in `violations()` afterwards, even when the code under
        guard caught the DemoError itself.
    """
    _guard.violations = []
    _guard.out = Path(os.path.abspath(out))
    # Importing would write bytecode (and its __pycache__) wherever the module lives.
    wrote_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        yield
    finally:
        sys.dont_write_bytecode = wrote_bytecode
        _guard.out = None


def violations():
    """What the last guarded block attempted and was refused (a list of sentences)."""
    return list(_guard.violations)


class Screen(io.StringIO):
    """Where the console writes. Notices when the wizard asks for Enter or for releases."""

    def __init__(self):
        super().__init__()
        self.asked_for_enter = threading.Event()
        self.asked_for_releases = False

    def write(self, text):
        """Keep the text, and note the Enter prompt and the picker when they appear."""
        if ENTER_PROMPT in text:
            self.asked_for_enter.set()
        if PICKER_PROMPT in text:
            self.asked_for_releases = True
        return super().write(text)


class Keyboard:
    """The person installing: says yes to every offer, and presses Enter when asked (at the
    release picker too, taking its default).

    A real terminal echoes what is typed, so the answer is printed after the prompt.

    Args:
        console: the recording console.
        screen: its Screen, to know when Enter is asked for.
    """

    def __init__(self, console, screen):
        self.console = console
        self.screen = screen
        self.answers = 0
        self.error = None  # the DemoError it raised, kept for a wizard that catches it

    def __call__(self):
        """Answer one prompt (the ``input_fn`` the wizard reads from).

        Raises:
            DemoError: more than MAX_ANSWERS prompts were answered: the wizard is asking the
                same thing again and again, most likely the picker, under new words.
        """
        self.answers += 1
        if self.answers > MAX_ANSWERS:
            self.error = DemoError(
                f"the wizard asked more than {MAX_ANSWERS} questions; has the release picker's "
                f"prompt changed from {PICKER_PROMPT!r}? Update PICKER_PROMPT in this script."
            )
            raise self.error
        if threading.current_thread().name == desktop.ENTER_THREAD_NAME:
            self.screen.asked_for_enter.wait(timeout=ENTER_TIMEOUT)
            self.console.print()  # a terminal echoes the Enter as a line break
            return ""
        if self.screen.asked_for_releases:  # Enter: the picker's default, All three
            self.screen.asked_for_releases = False
            self.console.print()
            return ""
        self.console.print("y", markup=False, highlight=False)
        return "y"


def _client(seen, version):
    """A client's entry in the MCP client record: the demo's clone answered it."""
    at = seen.isoformat()
    return {"last_seen": at, "version": version, "servers": {str(CLONE): at}}


class DemoMachine:
    """Scripted answers for everything the wizard asks of the machine."""

    def __init__(self):
        self.console = None
        self.registered = False
        self.unexpected = []
        self.added = []

    # Commands: every subprocess the flow starts goes through here, and none is run.
    def run(self, cmd, *, cwd=None, env=None, timeout=None, stream=False, stdin_devnull=False):
        """A runner.run stand-in: a scripted RunResult for each command the wizard runs.

        Args:
            cmd: the argv the wizard would have run.
            cwd, env, timeout, stdin_devnull: accepted and ignored.
            stream: when True, the command's live output is printed, as it would be.

        Returns:
            RunResult. A command with no scripted answer fails, and is reported at the end.
        """
        argv = [str(part) for part in cmd]
        python = str(mcp_env.mcp_python(CLONE))
        if argv in (["docker", "info"], ["pgrep", "-x", "cron"]) or argv[0] == "open":
            return _ok()
        if argv == ["docker", "info", "--format", "{{.MemTotal}}"]:
            return _ok("8326000000\n")  # a virtual machine made with 8 GB
        if argv == ["docker", "compose", "version"]:
            return _ok("Docker Compose version v2.31.0\n")
        if argv[:3] == ["docker", "ps", "-a"]:
            return _ok()  # no containers yet, so no other copy's either
        if argv == ["docker", "compose", "up", "-d", "--build"]:
            if stream:
                self.console.print(COMPOSE_ELISION, style="dim", markup=False, highlight=False)
            return _ok()
        if argv[1:4] == ["-P", "-m", "venv"] or argv[1:5] == ["-P", "-m", "pip", "install"]:
            return _ok()
        if argv == [python, "mcp/server.py"]:  # the start-up probe: it starts, then exits
            return _ok()
        if argv[:2] == [python, str(CLONE / "installer" / "mcp_smoke.py")]:
            return _ok(json.dumps({"tools": sorted(claude_step.EXPECTED_TOOLS)}) + "\n")
        if argv[:3] == ["claude", "mcp", "get"]:
            if not self.registered:
                return RunResult(1, "", f'No MCP server found with name: "{argv[3]}".\n')
            return _ok(f"{argv[3]}:\n  Scope: User config\n  Command: {python}\n")
        if argv[:3] == ["claude", "mcp", "remove"]:
            was, self.registered = self.registered, False
            return _ok() if was else RunResult(1, "", "")
        if argv[:3] == ["claude", "mcp", "add"]:
            self.registered = True
            return _ok()
        if argv[:2] == ["git", "-C"] and argv[3:] == ["describe", "--tags", "--always"]:
            return _ok(f"{VERSION}\n")
        if argv == ["crontab", "-l"]:
            return RunResult(1, "", "crontab: no crontab for you\n")
        self.unexpected.append(argv)
        return RunResult(1, "", "the demo machine has no answer for this command")

    def http_get(self, url, timeout=5):
        """Every local service answers."""
        return 200, '{"result": {}}'

    def http_post(self, url, document, timeout=5):
        """The search model is awake."""
        return 200, "{}"

    def which(self, name, path=None):
        """shutil.which on the demo machine."""
        return WHICH.get(name)

    def exists(self, path):
        """Path.exists on the demo machine."""
        return str(path) in FILES

    def disk_usage(self, _path):
        """shutil.disk_usage on the demo machine."""
        return SimpleNamespace(free=DISK_FREE_GB * 2**30)

    def sleep(self, _seconds):
        """Waiting takes no time."""

    def empty_stores(self, *_args):
        """The stores before anything is added: empty, so the install is a fresh one."""
        empty = SimpleNamespace(point_count=lambda: 0, entity_count=lambda: 0)
        return None, empty, empty, None

    def release_wiring(self):
        """release_changes.connect on the demo machine: the published index; no store or feed.

        The adds' ops do nothing (the wizard narrates them, and `add_release` calls them).
        """

        def quiet(*_args, **_kwargs):
            return None

        ops = AddOps(
            download=lambda _client, _tag, asset, dest, _sha256: Path(dest) / asset,
            decompress=lambda archive: str(archive),
            restore_arango_dump=quiet,
            drop_database=quiet,
            ensure_named_graph=quiet,
            ensure_payload_indexes=quiet,
            staging_writer=quiet,
            ensure_lexical_index=quiet,
            free_space=lambda _folder: DISK_FREE_GB * 2**30,
        )
        return Wiring(
            index=RELEASE_INDEX,
            endpoints=SimpleNamespace(kg_schema="v3"),
            qdrant=None,
            arango=None,
            client_for=lambda entry: entry.feed_tag,
            work_dir=state_paths.default_work_dir(ENV, HOME),
            add_ops=ops,
        )

    def add_release(self, entry, *, client, ops, work_dir, **_kwargs):
        """consumer.releases.add.add_release: one release's add, said phase by phase.

        Nothing is downloaded or restored. ``ops`` are the wizard's narrated ones, called in
        the order the real add calls them (tests/test_readme_shots.py pins it to add.py), so
        each phase prints the wizard's own words. The first add also creates the live
        graph's structure, as the real one does on empty stores.

        Returns:
            The add's result: no diffs applied (each feed is at its baseline), no warnings.
        """
        tag, work = entry.feed_tag, Path(work_dir)
        ops.download(client, tag, QDRANT_ASSET.format(tag=tag), work, "")
        archive = ops.download(client, tag, ARANGO_ASSET, work, "")
        dump = ops.decompress(archive)
        staging = release_add.staging_database(entry.name)
        ops.drop_database(staging)
        ops.restore_arango_dump(staging, dump, import_data=True)
        if not self.added:
            ops.restore_arango_dump(import_step.ARANGO_DB, dump, import_data=False)
        ops.ensure_named_graph()
        ops.drop_database(staging)
        ops.ensure_payload_indexes()
        ops.ensure_lexical_index()
        self.added.append(entry.name)
        return SimpleNamespace(diffs_applied=0, warnings=[])

    def releases_later(self, env=None, home=None):
        """installer.status's releases section later that day: every added release held."""
        return {
            "install": "releases",
            "held": sorted(self.added),
            "default": "current",
            "newest": RELEASE_INDEX.current,
            "repeated_failures": [],
            "kept": [],
            "pending_adds": [],
        }

    def build_bundle(self, repo_root, out_dir, version, *, home=None):
        """desktop.build_bundle without writing it: where it would have gone."""
        return Path(out_dir) / desktop.BUNDLE_NAME

    def write_crontab(self, run, new_tab):
        """cron._write_crontab without its temp file: the crontab takes the new line."""
        return True

    def clients_during_install(self):
        """The MCP client record while the wizard waits: Claude Desktop has connected."""
        return {"claude-ai": _client(DESKTOP_SEEN, "1.2.0")}

    def clients_later(self, env=None, home=None):
        """The MCP client record later that day: Claude Code has connected too."""
        clients = self.clients_during_install()
        clients["claude-code"] = _client(CODE_SEEN, "2.1.0")
        return clients


class DemoPath(type(Path())):
    """A path whose exists() answers for the demo machine (for installer.status)."""

    def exists(self, *, follow_symlinks=True):
        """Path.exists on the demo machine."""
        return str(self) in FILES


@contextlib.contextmanager
def demo_machine(machine):
    """For the length of the run, answer the installer's direct looks at the machine.

    These are the places that read the machine without going through an injected step:

    - os.environ: HOME is /Users/you and the state dir is the default (the receipt prints
      both), install.sh's banner is taken as shown, as it is in a one-line install, and
      the variables that change how Rich draws are unset (see _UNSET);
    - pwd.getpwuid: the account's own home is /Users/you (the status names Claude Code's
      settings file from it);
    - installer.cli._repo_root: the clone is /Users/you/embeddington (the receipt);
    - stack.read_password: the clone's consumer/.env holds a password (compose_up reads it
      before it runs compose), and stack.ensure_qdrant_key: and Qdrant's key;
    - desktop.detect_desktop: Claude Desktop is in /Applications;
    - desktop.build_bundle: the extension is not written;
    - shutil.which: only the demo machine's programs exist (cron records where docker is);
    - installer.status's update_record.staleness: "now" is DEMO_NOW, not the real clock;
    - cron._write_crontab: no temp file is written;
    - installer.status's which, Path.exists and client record: Claude Code is installed
      and wired, and both Claudes have connected;
    - consumer.releases.add.add_release: each add only says its phases (`add_release`);
    - the files a release add records (the releases still to add, the KG schema, and that
      releases are held), which print nothing: not written;
    - installer.status's release state: the releases this run added are held;
    - the run history and the lock of a run that is going: not written.

    Args:
        machine: the DemoMachine whose answers to give.
    """
    env = {k: v for k, v in os.environ.items() if k not in _UNSET}
    env.update(HOME=str(HOME), EMBEDDINGTON_BANNER_SHOWN="1")
    detect = functools.partial(desktop.detect_desktop, exists=machine.exists)
    with contextlib.ExitStack() as patches:
        patches.enter_context(mock.patch.dict(os.environ, env, clear=True))
        account = SimpleNamespace(pw_dir=str(HOME))
        patches.enter_context(mock.patch.object(pwd, "getpwuid", lambda _uid: account))
        patches.enter_context(mock.patch.object(cli, "_repo_root", lambda: CLONE))
        patches.enter_context(mock.patch.object(stack, "read_password", lambda _path: "demo"))
        patches.enter_context(mock.patch.object(stack, "ensure_qdrant_key", lambda _path: False))
        patches.enter_context(mock.patch.object(desktop, "detect_desktop", detect))
        patches.enter_context(mock.patch.object(desktop, "build_bundle", machine.build_bundle))
        patches.enter_context(mock.patch("shutil.which", machine.which))
        patches.enter_context(
            mock.patch.object(
                status,
                "update_record",
                SimpleNamespace(
                    staleness=lambda record, now=None: update_record.staleness(record, DEMO_NOW),
                    clone_version=update_record.clone_version,
                    code_is_stuck=update_record.code_is_stuck,
                    read_time=update_record.read_time,
                ),
            )
        )
        patches.enter_context(mock.patch.object(cron, "_write_crontab", machine.write_crontab))
        patches.enter_context(
            mock.patch.object(status, "shutil", SimpleNamespace(which=machine.which))
        )
        patches.enter_context(mock.patch.object(status, "Path", DemoPath))
        patches.enter_context(mock.patch.object(release_add, "add_release", machine.add_release))
        patches.enter_context(mock.patch.object(pending_adds, "write", lambda *_args: None))
        patches.enter_context(mock.patch.object(history, "record", lambda *_a, **_k: None))
        patches.enter_context(
            mock.patch.object(background, "in_front", lambda *_args: contextlib.nullcontext())
        )
        patches.enter_context(
            mock.patch.object(import_step, "_persist_kg_schema", lambda *_args: None)
        )
        patches.enter_context(
            mock.patch.object(import_step, "persist_legacy_releases", lambda *_args: None)
        )
        patches.enter_context(mock.patch.object(status, "_releases", machine.releases_later))
        patches.enter_context(
            mock.patch.object(
                status,
                "mcp_clients",
                SimpleNamespace(read_clients=machine.clients_later, seen_by=mcp_clients.seen_by),
            )
        )
        yield


class Stills:
    """Saves the console's output, page by page, as numbered SVGs.

    Args:
        out: the folder to write into.
    """

    def __init__(self, out):
        self.out = Path(out)
        self.saved = []

    def save(self, console, slug, title):
        """Write everything printed since the last save as install-<n>-<slug>.svg.

        Args:
            console: the recording console (cleared by this).
            slug: the picture's name.
            title: the window title drawn above it.

        Raises:
            DemoError: nothing was printed since the last save.
        """
        if not console.export_text(clear=False).strip():
            raise DemoError(f"the {slug} picture would be empty")
        for line in console.export_text(clear=False).splitlines():
            if len(line) > WIDTH:
                # The SVG export crops a soft-wrapped line at the console width, so the
                # picture would end this line mid-sentence.
                raise DemoError(
                    f"the {slug} picture has a line wider than the {WIDTH}-column console "
                    f"({len(line)} columns): {line!r}"
                )
        svg = _REMOTE_FONT.sub("", console.export_svg(title=title, clear=True))
        if 'url("http' in svg:
            raise DemoError("Rich's SVG names a remote font this script doesn't strip")
        path = self.out / f"install-{len(self.saved) + 1}-{slug}.svg"
        path.write_text(svg, encoding="utf-8")
        self.saved.append(path)


def _console():
    screen = Screen()
    # Never a terminal, never interactive: a terminal console would animate the wizard's
    # spinners into the recording, frames nobody sees in a picture.
    console = Console(
        record=True, width=WIDTH, file=screen, force_terminal=False, force_interactive=False
    )
    return console, screen


def _install_deps(machine, console, stills):
    """The wizard's step functions on the demo machine, saving a picture at each boundary.

    Steps that print something are the real ones with the machine injected; steps that
    only write files (and print nothing) are stand-ins that write nothing.
    """
    title = f"embeddington-setup — {CLONE}"

    def ensure_docker(con, assume_yes, input_fn):
        docker_ladder.ensure_docker(
            con,
            machine.run,
            platform="macos",
            assume_yes=assume_yes,
            which=machine.which,
            input_fn=input_fn,
            sleep=machine.sleep,
            exists=machine.exists,
            env=dict(ENV),
            home=HOME,
        )
        stills.save(console, "check", title)

    def run_import(con, repo_root, password, *, repo, force_baseline, choose_releases, refill):
        # Empty stores and no cursor: the fresh install's path, which shows the wizard's
        # release picker (choose_releases) and adds each release chosen.
        return import_step.run_import(
            con,
            repo_root,
            password,
            repo=repo,
            force_baseline=force_baseline,
            env=ENV,
            home=HOME,
            cwd=CLONE,
            wiring_fn=machine.empty_stores,
            release_wiring_fn=machine.release_wiring,
            choose_releases=choose_releases,
            now=INSTALLED_AT.isoformat,
        )

    def record_update(_mode, pull_ok=None):
        stills.save(console, "graph", title)
        return True

    def claude_wiring(con, assume_yes, input_fn):
        wiring = claude_step.offer_claude_wiring(
            con,
            machine.run,
            CLONE,
            assume_yes=assume_yes,
            which=machine.which,
            input_fn=input_fn,
            platform="darwin",
            home=HOME,
            read_clients=machine.clients_during_install,
            sleep=machine.sleep,
            now=lambda: INSTALLED_AT,
            http_post=machine.http_post,
        )
        stills.save(console, "claude", title)
        return wiring

    return {
        # The walkthrough is interactive: nothing is ever queued for a person.
        "propose": lambda kind, params, why: None,
        "waiting": lambda: [],
        "detect_state": lambda _con: FRESH_MAC,
        "read_update_record": lambda: None,
        "run_preflight": lambda _con: preflight.run_preflight(
            machine.run,
            machine.http_get,
            disk_path=str(CLONE),
            version_info=PYTHON,
            disk_usage=machine.disk_usage,
            connect=lambda _port: False,
        ),
        "ensure_docker": ensure_docker,
        "ensure_env": lambda _con: CLONE / "consumer" / ".env",
        "read_password": lambda _con: "demo",
        "own_containers": lambda: None,
        "compose_up": lambda _con: stack.compose_up(machine.run, CLONE / "consumer"),
        "key_note_told": lambda: None,
        "wait_for_services": lambda con: stack.wait_for_services(
            con, machine.http_get, sleep=machine.sleep, clock=lambda: 0.0
        ),
        "run_import": run_import,
        "proof_of_life": lambda _con: import_step.proof_of_life(lambda: POINTS, lambda: ENTITIES),
        "record_update": record_update,
        "claude_wiring": claude_wiring,
        "refresh_windows_claude": lambda _say: windows_claude.Refreshed("absent", "absent"),
        "windows_claude_told": lambda: None,
        "windows_claude_state": lambda: None,
        "asks_windows": lambda: False,
        "install_cron": lambda con, assume_yes, input_fn: cron.install_cron(
            con, machine.run, CLONE, assume_yes=assume_yes, input_fn=input_fn
        ),
        "move_due": lambda: False,
        "record_install_path": lambda: True,
        "write_shim": lambda: "written",
        "command_target_present": lambda: True,
        "offer_path_entry": lambda con, assume_yes, input_fn: path_shim.offer_path_entry(
            con,
            home=HOME,
            env=ENV,
            platform="darwin",
            assume_yes=assume_yes,
            input_fn=input_fn,
        ),
    }


def draw_install(machine, stills):
    """A first install, interactive, on the demo machine: four pictures.

    Args:
        machine: the DemoMachine whose answers to give.
        stills: where each picture is saved.

    Raises:
        DemoError: the wizard didn't finish cleanly.
    """
    console, screen = _console()
    machine.console = console
    deps = _install_deps(machine, console, stills)
    keyboard = Keyboard(console, screen)
    code = cli.main([], console=console, deps=deps, input_fn=keyboard)
    if keyboard.error is not None:  # the clearer error, even if the wizard caught it
        raise keyboard.error
    if code != 0:
        raise DemoError(f"the wizard exited {code}:\n{console.export_text()}")
    stills.save(console, "receipt", f"embeddington-setup — {CLONE}")


def draw_status(machine, stills):
    """``embeddington status`` later the same day: one picture.

    Args:
        machine: the DemoMachine whose answers to give.
        stills: where the picture is saved.
    """
    console, _screen = _console()
    deps = {
        "detect_state": lambda _con: UP_AND_RUNNING,
        # The install's own graph load, read against the demo clock.
        "read_update_record": lambda: {
            "at": INSTALLED_AT.isoformat(),
            "version": VERSION,
            "mode": "releases",
        },
        "cron_present": lambda: True,
        "cron_time": lambda: "06:00",
        "scheduler": lambda: "launchd",
        "network_open": lambda: False,
        "unsure_line": lambda: None,
        "registration": lambda: claude_step.Registration(
            str(mcp_env.mcp_python(CLONE)), str(CLONE / "mcp" / "server.py"), None
        ),
    }
    report = status.collect_status(
        deps, run=machine.run, repo_root=CLONE, env=ENV, home=HOME, platform="darwin"
    )
    status.render_status(console, report, now=DEMO_NOW)
    stills.save(console, "status", "embeddington status")


# As high as Home is on the demo, so the picture shows it whole and without a scrollbar.
APP_SIZE = (100, 57)
APP_PICTURE = "app-home.svg"


def draw_app_home(out):
    """Draw the app's Home, from the demo's app and its made-up data, as ``app-home.svg``.

    The app runs headless at 100x57 in the default theme (lane-oil), on the demo's doubles
    (`installer.tui.demo`), so it reads and writes nothing real. The clocks the control
    center reads are frozen, and NO_COLOR and FORCE_COLOR are cleared for the run.

    Args:
        out: the folder to write the picture into.

    Returns:
        The path written.

    Raises:
        DemoError: the screen never finished drawing its reads.
    """
    import asyncio
    import time
    from datetime import date

    from installer.tui.app import EmbeddingtonApp
    from installer.tui.bridge import Offered
    from installer.tui.control import ControlCenter, common, home
    from installer.tui.demo import DEMO_NOW as APP_NOW
    from installer.tui.demo import FakeBridge, FakeFlowRunner

    def settled(app):
        screen = app.screen
        nodes = [screen, *screen.walk_children()]
        return (
            isinstance(screen, ControlCenter)
            and all(node.is_mounted for node in nodes)
            and all(worker.is_finished for worker in app.workers)
            and not any(getattr(node, "_inflight", None) for node in screen.query("*"))
        )

    async def run():
        bridge = FakeBridge(installed=True)
        bridge.offered_data.append(
            Offered("brazil", "Brazil", "updated", 580_000_000, 2_300_000_000, None)
        )
        app = EmbeddingtonApp(bridge, FakeFlowRunner(bridge=bridge), start="control")
        async with app.run_test(size=APP_SIZE) as pilot:
            deadline = time.monotonic() + 15
            quiet = 0
            while quiet < 5:  # settled on five checks in a row, so a late redraw can't slip by
                if time.monotonic() > deadline:
                    raise DemoError("the app's Home never finished drawing")
                quiet = quiet + 1 if settled(app) else 0
                await pilot.pause(0.05)
            return app.export_screenshot()

    saved = {key: os.environ.pop(key, None) for key in ("NO_COLOR", "FORCE_COLOR")}
    originals = (common.now, home.now, home.today)
    common.now, home.now, home.today = (
        (lambda: APP_NOW),
        (lambda: APP_NOW),
        (lambda: date(2026, 12, 12)),
    )
    try:
        svg = asyncio.run(run())
    finally:
        common.now, home.now, home.today = originals
        os.environ.update({k: v for k, v in saved.items() if v is not None})
    svg = _REMOTE_FONT.sub("", svg)
    if 'url("http' in svg:
        raise DemoError("Textual's SVG names a remote font this script doesn't strip")
    path = Path(out) / APP_PICTURE
    path.write_text(svg, encoding="utf-8")
    return path


def draw(out):
    """Draw every picture into ``out``.

    Args:
        out: the folder to write into (created if missing).

    Returns:
        The paths written, in order.

    Raises:
        DemoError: the flow asked the demo machine something it has no answer for.
    """
    measured, offered = sorted(RELEASE_COUNTS), sorted(RELEASE_INDEX.names())
    if measured != offered:
        raise DemoError(f"the demo index offers {offered}; docs/release-counts.json has {measured}")
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    machine = DemoMachine()
    stills = Stills(out)
    with guarded(out), demo_machine(machine):
        draw_install(machine, stills)
        draw_status(machine, stills)
        app_home = draw_app_home(out)
    if violations():
        raise DemoError(f"the demo run reached outside its folder: {violations()}")
    if machine.unexpected:
        raise DemoError(f"commands the demo machine has no answer for: {machine.unexpected}")
    return [*stills.saved, app_home]


def main(argv=None):
    """Command line: draw the pictures into docs/images/, or --out DIR.

    Returns:
        0 on success, 1 when the demo run went off script.
    """
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="folder to write into")
    args = parser.parse_args(argv)
    try:
        written = draw(args.out)
    except DemoError as exc:
        print(f"readme_shots: {exc}", file=sys.stderr)
        return 1
    stale = sorted(set(args.out.glob("install-*.svg")) - set(written))
    for path in written:
        print(path)
    if stale:
        print(f"not drawn by this run (delete if obsolete): {[p.name for p in stale]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
