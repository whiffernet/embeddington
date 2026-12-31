"""``embeddington`` on a real terminal and a made-up machine, for the test that uninstalls from it.

Usage: ``uninstall_terminal.py FOLDER MODE``. MODE is ``app`` (open the app, choose Uninstall there
and go on), ``slow`` (the same, and a reading ends once FOLDER.go-on is there), ``quit`` (that
reading too, but the app is quit the ordinary way), ``listing`` (as ``app``, and the command's list
waits for that file), ``command`` (``embeddington uninstall`` as typed), or ``program``, ``file``
or ``cut``, which try the guard. The questions are answered on the terminal. ``FOLDER/pid`` says
which process this is, and ``FOLDER/report.json`` at the end how it went.

Nothing real is in reach. The first thing here is a guard that ends this process on a program that
is started, a connection, and a file written or removed outside FOLDER; it writes down which.
"""

import os
import sys

FOLDER = os.path.realpath(sys.argv[1])
REFUSED = 97
NEVER = {
    "os.exec",
    "os.fork",
    "os.forkpty",
    "os.posix_spawn",
    "os.system",
    "pty.spawn",
    "shutil.rmtree",
    "socket.connect",
    "subprocess.Popen",
}
FILES = {
    "os.chmod",
    "os.link",
    "os.mkdir",
    "os.remove",
    "os.rename",
    "os.rmdir",
    "os.symlink",
    "os.truncate",
}
WRITES = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND


def _inside(path):
    if isinstance(path, int) or path in ("/dev/tty", "/dev/null"):
        return True
    return os.path.realpath(os.fsdecode(path)).startswith(FOLDER + os.sep)


def _guard(event, args):
    if event in NEVER:
        wrong = True
    elif event in FILES:
        wrong = not all(_inside(a) for a in args[:2] if isinstance(a, str | bytes | os.PathLike))
    elif event == "open":
        path, mode, flags = args
        writes = bool(flags & WRITES) if isinstance(flags, int) else set(mode or "") & set("wax+")
        wrong = bool(writes) and not _inside(path)
    else:
        return
    if wrong:
        with open(os.path.join(FOLDER, "refused"), "a", encoding="utf-8") as f:
            f.write(f"{event} {args!r}\n")
        os._exit(REFUSED)


sys.addaudithook(_guard)
with open(os.path.join(FOLDER, "pid"), "w", encoding="utf-8") as own:
    own.write(str(os.getpid()))
if sys.argv[2] == "program":
    os.execv("/no/such/program", ["program"])
if sys.argv[2] == "file":
    os.remove("/no/such/file")
if sys.argv[2] == "cut":
    os.truncate(FOLDER + ".outside", 0)

import json  # noqa: E402 - the guard comes first
import signal  # noqa: E402
import termios  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402

from textual.widgets import Button  # noqa: E402

from installer import cli, command, runner, tui  # noqa: E402
from installer.engine.context import EngineContext  # noqa: E402
from installer.tui import app as app_module  # noqa: E402
from installer.tui import bridge as bridge_module  # noqa: E402
from installer.tui import flows as flows_module  # noqa: E402
from installer.tui.control.paths import PathsTab  # noqa: E402
from installer.tui.control.uninstall import UninstallScreen  # noqa: E402
from installer.tui.demo import FakeBridge, FakeFlowRunner  # noqa: E402
from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps  # noqa: E402
from tests.installer.tui.conftest import (  # noqa: E402
    focus_and_press,
    mounted,
    on_top,
    press_within,
    wait_until,
)
from tests.installer.uninstall_box import READS, Box, StrictRun  # noqa: E402

# A suite started in the background by a script passes on an ignored Ctrl-C.
signal.signal(signal.SIGINT, signal.default_int_handler)

MODE = sys.argv[2]
box = Box(FOLDER)
before = box.files()
report = {"questions": 0}


def wait_for_the_test():
    """Wait until the test says how it goes on."""
    deadline = time.monotonic() + 20
    while not os.path.exists(FOLDER + ".go-on") and time.monotonic() < deadline:
        time.sleep(0.05)


class SlowRun(StrictRun):
    """The made-up machine's programs; ``du`` ends only when the test says so."""

    def __call__(self, cmd, **how):
        """Wait, then answer."""
        if cmd[0] == "du":
            wait_for_the_test()
        return super().__call__(cmd, **how)


class SlowBridge(FakeBridge):
    """The demo's bridge; one reading ends only when the test says so, and fails."""

    def metrics(self):
        """Wait, then fail."""
        report["held"] = report.get("held", 0) + 1
        wait_for_the_test()
        report["let_go"] = report.get("let_go", 0) + 1
        raise RuntimeError("a reading that ended late")


def refuse(*_args, **_kwargs):
    """Stand in for what would act on the real machine."""
    os._exit(REFUSED)


async def choose_uninstall(pilot):
    """Go through the app to the way on."""
    app = pilot.app
    try:
        await wait_until(pilot, lambda: app.screen.query(PathsTab))
        await press_within(pilot, "6")
        await focus_and_press(pilot, app.screen.query_one("#uninstall", Button), "enter")
        await wait_until(pilot, lambda: on_top(app, UninstallScreen))
        await wait_until(pilot, lambda: mounted(app.screen, ".uninstall-row"))
        await press_within(pilot, "shift+tab")
        await wait_until(pilot, lambda: app.focused is app.screen.query_one("#yes", Button))
        await press_within(pilot, "enter")
    except BaseException as exc:  # `pytest.fail` too: the app would stay open for good
        report["failed"] = repr(exc)
        app.exit(return_code=96)


async def quit_while_reading(pilot):
    """Quit the ordinary way, with the slow reading still going on."""
    try:
        await wait_until(pilot, lambda: report.get("held"))
        await press_within(pilot, "q")
    except BaseException as exc:  # as above
        report["failed"] = repr(exc)
        pilot.app.exit(return_code=96)


def answer():
    """Read an answer from the terminal, as `input` does, and note how the terminal is."""
    report["questions"] += 1
    if report["questions"] == 1:
        report["echo"] = bool(termios.tcgetattr(0)[3] & termios.ECHO)
        report["lines"] = bool(termios.tcgetattr(0)[3] & termios.ICANON)
        report["ctrl_z"] = signal.getsignal(signal.SIGTSTP) is signal.SIG_DFL
        report["reading"] = _readers()
    return input()


def _readers():
    return sum(thread.name.startswith("asyncio") for thread in threading.enumerate())


if MODE == "listing":
    box.run = SlowRun(READS)
runner.run = refuse
cli._production_deps = refuse
cli._repo_root = lambda: box.repo
tui.choose_front_end = lambda **_how: "tui"
EngineContext.production = classmethod(lambda cls, *_a, **_k: None)
bridge_module.Bridge = lambda _ctx: SlowBridge() if MODE in ("slow", "quit") else FakeBridge()
flows_module.FlowRunner = FakeFlowRunner
real_run = app_module.EmbeddingtonApp.run
pilot_of_the_app = quit_while_reading if MODE == "quit" else choose_uninstall
app_module.EmbeddingtonApp.run = lambda self: real_run(self, auto_pilot=pilot_of_the_app)

deps = make_deps(Recorder(state=ALL_GOOD)) | {"run_uninstall": box.uninstall}
code = command.main(["uninstall"] if MODE == "command" else [], deps=deps, input_fn=answer)
report |= {
    "same_files": box.files() == before,
    "deleted": box.deleted,
    "calls": box.run.calls,
    "strangers": box.run.strangers,
}
with open(os.path.join(FOLDER, "report.json"), "w", encoding="utf-8") as f:
    json.dump(report, f)
raise SystemExit(code)
