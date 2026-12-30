"""Stand-in processes for the background run's tests. Nothing of the installer's flows runs.

Usage: ``background_standin.py MODE [ARG...]``, with ``STANDIN_DIR`` naming the test's folder.
Every mode that is a run first writes ``pid-PID`` there, so the test can end it. The modes:

    wait              wait for the file ``go``, then print a result document
    steps NAME:STATE  report these step events, then ``wait``
    say               copy the file ``say`` to stderr, then ``wait``
    half              print half a result document
    leave             start a process that outlives this one, then print a result
    start             start a background run of ``wait`` and print the ``run-started`` document;
                      ``start hold`` then stays, as a shell on a terminal does
    ignore-go         wait 60 s at most; what ``leave`` leaves behind
"""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from installer import background
from installer.engine import progress
from installer.engine.context import EngineContext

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
    }
    print(json.dumps(doc, indent=2))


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
    if mode == "half":
        print('{"schema": 1, "kind": "install-re')
        return
    if mode == "steps":
        on_step = progress.from_env(os.environ, now=EngineContext.production(FOLDER).now)
        for event in args:
            on_step(*event.split(":"))
    if mode == "say":
        sys.stderr.write((FOLDER / "say").read_text())
        sys.stderr.flush()
    (FOLDER / f"up-{os.getpid()}").touch()
    until("go")
    result()


if __name__ == "__main__":
    main(*sys.argv[1:])
