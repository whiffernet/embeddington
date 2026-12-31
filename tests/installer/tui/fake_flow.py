"""A stand-in for the installer child process, for the FlowRunner tests.

Usage: ``fake_flow.py MODE [EXIT_CODE]``.

- ``ok N``: prints lines to stderr, appends three progress events to
  ``$EMBEDDINGTON_PROGRESS_FILE``, prints one JSON document to stdout, exits N.
- ``stdin``: checks that stdin is /dev/null (not a terminal, reads as empty), exits 0.
- ``who``: prints who `levels.actor` says runs it, as one JSON document, exits 0.
- ``garbage``: prints text that isn't JSON to stdout, exits 0.
- ``sleep``: starts a grandchild, names both pids on stderr, then sleeps 60 s.
- ``stubborn``: ignores SIGTERM, says so on stderr, then sleeps 60 s.
- ``orphan``: starts a 6 s grandchild that keeps stderr open, names it, exits 0 at once.
- ``unfinished N``: a whole line and then one without a newline on stderr, exits N.
- ``unfinished sleep``: the same, then sleeps 60 s.
- ``silent``: writes nothing at all, exits 0.
- ``flood``: 5 MB of lines on stderr and a 5 MB document on stdout, in turns, exits 0.
- ``detached``: starts a 6 s grandchild in its own session that keeps stderr open, names
  both pids, then sleeps 60 s.
"""

import json
import os
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

# What ``flood`` writes on each of its two pipes: 5 MB.
FLOOD_CHUNK = 1000
FLOOD_TURNS = 5000


def say(text):
    print(text, file=sys.stderr, flush=True)


def event(step, state, detail=None):
    path = os.environ["EMBEDDINGTON_PROGRESS_FILE"]
    line = {
        "step": step,
        "state": state,
        "detail": detail,
        "at": datetime.now(timezone.utc).isoformat(),
    }
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


def main(argv):
    mode = argv[0]
    if mode == "ok":
        say("Checking this computer")
        event("check", "start")
        say("[bold]x[/] [link=y]z")
        event("check", "done")
        time.sleep(0.3)  # one poll tick at least, so events arrive while the child runs
        event("docker", "start")
        say("Done")
        progress = os.environ["EMBEDDINGTON_PROGRESS_FILE"]
        print(json.dumps({"schema": 1, "kind": "fake", "progress": progress}))
        return int(argv[1])
    if mode == "stdin":
        assert not sys.stdin.isatty()
        # /dev/null itself, not whatever stdin the test run happens to have.
        assert os.path.samestat(os.fstat(0), os.stat(os.devnull))
        assert sys.stdin.read() == ""
        print(json.dumps({"schema": 1, "kind": "fake", "stdin": "empty"}))
        return 0
    if mode == "who":
        from installer.engine import levels

        who = levels.actor(os.environ, interactive=levels.is_interactive())
        print(json.dumps({"schema": 1, "kind": "fake", "who": who}))
        return 0
    if mode == "garbage":
        print("this is not json")
        return 0
    if mode == "sleep":
        grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        say(f"child {os.getpid()}")
        say(f"grandchild {grandchild.pid}")
        time.sleep(60)
        return 0
    if mode in ("orphan", "detached"):
        grandchild = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(6)"],
            start_new_session=mode == "detached",
        )
        say(f"grandchild {grandchild.pid}")
        if mode == "orphan":
            print(json.dumps({"schema": 1, "kind": "fake", "orphan": True}), flush=True)
            return 0
        say(f"child {os.getpid()}")
        time.sleep(60)
        return 0
    if mode == "unfinished":
        say("whole")
        sys.stderr.write("no newline")
        sys.stderr.flush()
        if argv[1] == "sleep":
            time.sleep(60)
            return 0
        return int(argv[1])
    if mode == "silent":
        return 0
    if mode == "flood":
        # In turns: a reader that empties one pipe before the other leaves this stuck.
        sys.stdout.write('{"schema": 1, "kind": "fake", "filler": "')
        for _ in range(FLOOD_TURNS):
            sys.stdout.write("x" * FLOOD_CHUNK)
            sys.stdout.flush()
            say("y" * (FLOOD_CHUNK - 1))
        print('"}', flush=True)
        return 0
    if mode == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        say(f"child {os.getpid()}")
        time.sleep(60)
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
