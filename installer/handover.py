"""Ends an update that an older version began, and starts the same command again with the new code.

Before v0.14.64 an update pulled new files and went on with the modules it had loaded. What it
imported after that was new, and didn't fit them: the update stopped with a traceback, before it
brought any data. An old version can't be mended, but the files it imports then are these new
ones. So the files that it imports first import this module before anything else of ours.

It is needed for as long as somebody may update from a version before v0.14.64. After that, it can
go, with the import in those files and `cli._commit_before`.

Importing it does the work. It uses nothing else of ours, because that may be of the older version.
"""

import atexit
import contextlib
import os
import signal
import sys
import threading

# Carries the clone's commit from before the pull to the new run. That it is there at all, also
# when it is empty, says that a hand-over has been.
UPDATED_FROM = "EMBEDDINGTON_UPDATED_FROM"
# The function in `installer.cli` that v0.14.64 and later load everything with before they pull.
SINCE_PRELOAD = "_load_the_program"
# What Ctrl-C, `kill` with the app's Stop, and a terminal that is closed send.
STOPS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _take_over():
    """End an older version's update that is running here; for anything else, do nothing.

    Raises:
        SystemExit: The update is an older version's. On the way out its code lets go of its locks
            and puts stdout back, and then `_start` takes the process over.
    """
    cli = sys.modules.get("installer.cli")
    # `main` stands at its end: without it, this is a new version's that is still being loaded.
    if not hasattr(cli, "main") or hasattr(cli, SINCE_PRELOAD) or UPDATED_FROM in os.environ:
        return
    # Every version runs its update in the main thread. In another one, SystemExit ends nothing.
    if threading.current_thread() is not threading.main_thread():
        return
    updating, chosen, by_command, since = False, False, False, ""
    frame = sys._getframe()
    while frame is not None:
        name, here = frame.f_code.co_name, frame.f_locals
        if frame.f_globals is vars(cli):
            updating = updating or name == "_update_flow"
            chosen = chosen or (name == "_menu" and not here["args"].yes)
            since = since or here.get("pre") or ""
        elif name == "main" and frame.f_globals.get("__name__") == "installer.command":
            by_command = True
        # These two go on after the update's own steps, to make the document a program reads.
        elif name == "flow_json_verb":
            updating = updating or here.get("kind") == "update-result"
        elif name == "apply_install":
            updating = updating or here.get("mode") == "update"
        frame = frame.f_back
    if not updating:
        return
    # The command as it was given, so that all of its options and Python's own are kept.
    command = [sys.executable, *sys.orig_argv[1:]]
    if chosen and by_command:
        command[len(command) - len(sys.argv[1:]) :] = ["update"]
    elif chosen:
        command.append("--update")  # the person has answered the menu already
    os.environ[UPDATED_FROM] = since
    _let_a_stop_win()
    atexit.register(_start, command)
    raise SystemExit(1)


def _let_a_stop_win():
    """From here on, a signal that stops the old run also calls off the start of the new one.

    The old run still has to unwind, and Python to wait for its threads. Whoever stops it then is
    told that it stopped. A signal without a handler ends the process, or is ignored, as before.
    """
    for number in STOPS:
        before = signal.getsignal(number)
        if not callable(before):
            continue

        def stop(signum, frame, before=before):
            atexit.unregister(_start)
            signal.signal(signum, before)  # the old code looks whether its own is there
            before(signum, frame)

        signal.signal(number, stop)


def _start(command):
    """Say that the update starts again, and make this process the new one.

    Returns only when that fails. The process then ends with the exit code it had, which is 1.
    """
    out = sys.stderr if "--json" in command else sys.stdout
    _say("The new version is in. The update now starts again with it.", out)
    for stream in (sys.stdout, sys.stderr):  # what was printed so far would be lost
        with contextlib.suppress(OSError, ValueError):
            stream.flush()
    try:
        os.execv(command[0], command)
    except OSError as exc:
        _say(
            f"The new version is in, but it couldn't be started: {exc}. "
            "Run the same command again to finish the update.",
            sys.stderr,
        )


def _say(text, stream):
    with contextlib.suppress(OSError, ValueError):  # the terminal may be gone
        print(text, file=stream, flush=True)


_take_over()
