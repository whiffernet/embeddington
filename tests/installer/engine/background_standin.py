"""Stand-in processes for the background run's tests. Nothing of the installer's flows runs.

Usage: ``background_standin.py MODE [ARG...]``, with ``STANDIN_DIR`` naming the test's folder.
Every mode that is a run first writes ``pid-PID`` there, so the test can end it. The modes:

    wait              wait for the file ``go``, then print a result document
    steps NAME:STATE  report these step events, then ``wait``
    look              print what a run prints: a heading, a long line, an error card
    say               copy the file ``say`` to stderr, then ``wait``
    half              print half a result document
    leave             start a process that outlives this one, then print a result
    noisy             start a process that keeps writing to the run's files, then ``wait``
    turn              report ``check``, say ``early``, wait for ``go``, then ``receipt``, ``late``
    start             start a background run of ``wait`` and print the ``run-started`` document;
                      ``start hold`` then stays, as a shell on a terminal does
    deaf              count each SIGTERM in ``asked`` and go on, then ``wait``
    ending            on SIGTERM print a result and end, as a run at its very end does
    family            start a process that writes ``child-asked`` when it gets SIGTERM, ``wait``
    approve           approve a change of its own, note how that went in ``approved``, ``wait``
    heir              what ``family`` starts
    ignore-go         wait 60 s at most; what ``leave`` leaves behind
    write-on          what ``noisy`` leaves behind: write, and count the rounds in ``rounds``
"""

import dataclasses
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from installer import background, cli, ui
from installer.engine import progress
from installer.engine.context import EngineContext
from installer.errors import SetupError

FOLDER = Path(os.environ["STANDIN_DIR"])


def until(name):
    """Wait for the file, in slices; give up after a minute so nothing is left for good."""
    for _ in range(600):
        if name and (FOLDER / name).exists():
            return
        time.sleep(0.1)
    raise SystemExit(1)


def result():
    """Print what a run prints last: one document, here with what the run was given."""
    doc = {
        "schema": 1,
        "kind": "install-result",
        "actor": os.environ.get("EMBEDDINGTON_ACTOR"),
        "progress": os.environ.get(progress.ENV_VAR),
        "own_session": os.getsid(0) == os.getpid(),
        "stdin": sys.stdin.read(),
        "argv": sys.argv[1:],
        "claude": os.environ.get("CLAUDECODE"),
        "status": {"run": "what the run saw of itself"},
    }
    if "--answers" in sys.argv:
        copy = Path(sys.argv[sys.argv.index("--answers") + 1])
        doc["answers"] = json.loads(copy.read_text())
    print(json.dumps(doc, indent=2))


def write_on():
    """Keep writing to all three files of the run that started this, for a minute at most."""
    steps = os.open(os.environ[progress.ENV_VAR], os.O_WRONLY | os.O_APPEND)
    event = json.dumps({"step": "receipt", "state": "start"}) + "\n"
    for number in range(1, 1200):
        os.write(1, b"OLD result\n")
        os.write(2, f"OLD child line {number}\n".encode())
        os.write(steps, event.encode())
        (FOLDER / "rounds.tmp").write_text(str(number))
        (FOLDER / "rounds.tmp").rename(FOLDER / "rounds")
        time.sleep(0.05)


def approve():
    """Approve a change that does nothing, as a run that has a person to ask would."""
    from installer.engine import changes, pending
    from tests.installer.engine.conftest import FakeChange

    changes.REGISTRY[FakeChange.kind] = FakeChange()
    ctx = EngineContext.production(FOLDER)
    ctx = dataclasses.replace(ctx, interactive=True)
    try:
        proposal = pending.propose(ctx, FakeChange.kind, {}, why="w")
        said = pending.apply_prepared(ctx, pending.prepare_approval(ctx, proposal.id)).status
    except Exception as exc:  # noqa: BLE001 - the test shows it
        said = repr(exc)
    (FOLDER / "approved.tmp").write_text(said)
    (FOLDER / "approved.tmp").rename(FOLDER / "approved")


def main(mode, *args):
    """Be the process ``mode`` names."""
    if mode == "ignore-go":
        until(None)
    if mode == "start":
        (FOLDER / f"ready-{os.getpid()}").touch()
        until("go-start")
        signal.signal(signal.SIGHUP, signal.SIG_DFL)  # so the run would be hung up too
        ctx = EngineContext.production(Path(__file__).resolve().parents[3], json_mode=True)
        command = [sys.executable, __file__, "wait"]
        doc = background.start(ctx, "install", command)
        (FOLDER / f"started-{os.getpid()}.tmp").write_text(json.dumps(doc))
        (FOLDER / f"started-{os.getpid()}.tmp").rename(FOLDER / f"started-{os.getpid()}.json")
        if args:
            until("never")
        return
    (FOLDER / f"pid-{os.getpid()}").touch()
    if mode == "leave":
        left = subprocess.Popen([sys.executable, __file__, "ignore-go"])
        (FOLDER / f"pid-{left.pid}").touch()
        result()
        return
    if mode == "write-on":
        write_on()
        return
    if mode == "heir":
        signal.signal(signal.SIGTERM, lambda *_: ((FOLDER / "child-asked").touch(), sys.exit(0)))
        (FOLDER / "heir-up").touch()
        until(None)
    if mode == "family":
        left = subprocess.Popen([sys.executable, __file__, "heir"])
        (FOLDER / f"pid-{left.pid}").touch()
        until("heir-up")
    if mode == "approve":
        approve()
    if mode == "deaf":

        def count(*_args):
            with open(FOLDER / "asked", "a") as f:
                f.write("x")

        signal.signal(signal.SIGTERM, count)
    if mode == "ending":
        signal.signal(signal.SIGTERM, lambda *_: (FOLDER / "go").touch())
    if mode == "noisy":
        left = subprocess.Popen([sys.executable, __file__, "write-on"])
        (FOLDER / f"pid-{left.pid}").touch()
    if mode == "turn":
        on_step = progress.from_env(os.environ, now=EngineContext.production(FOLDER).now)
        on_step("check", "start")
        print("early", file=sys.stderr, flush=True)
        (FOLDER / f"up-{os.getpid()}").touch()
        until("go")
        on_step("receipt", "start")
        print("late", file=sys.stderr, flush=True)
        result()
        return
    if mode == "half":
        print('{"schema": 1, "kind": "install-re')
        return
    if mode == "steps":
        on_step = progress.from_env(os.environ, now=EngineContext.production(FOLDER).now)
        for event in args:
            on_step(*event.split(":"))
    if mode == "look":
        ctx = EngineContext.production(FOLDER, json_mode=True)
        ui.rule(ctx.console, "Local stack")
        cli._Kept(ctx.console).rule("Receipt")
        ctx.console.print((FOLDER / "say").read_text(), markup=False)
        ui.show_error(ctx.console, SetupError("EMB-21", "It is off. " * 20, "Start it."))
    if mode == "say":
        sys.stderr.write((FOLDER / "say").read_text())
        sys.stderr.flush()
    (FOLDER / f"up-{os.getpid()}").touch()
    until("go")
    result()


if __name__ == "__main__":
    main(*sys.argv[1:])
