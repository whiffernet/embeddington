"""A whole program of ours, of any version, in a clone of its own. Started by `test_old_updates`.

It runs one command of the clone that ``CLONE`` names, with the stand-ins that the clone's own
tests have. git is real, and so is the start of the new version in this process's place: this
file is then run once more, and finds the clone's new files.

Nothing else of this computer is there. Before any of our code is loaded, a hook that can't be
taken out again refuses every other program, every connection and every file outside ``WORLD``,
each with the error that a computer without them gives.
"""

import errno
import json
import os
import socket
import sys
from pathlib import Path

WORLD, CLONE = Path(os.environ["WORLD"]).resolve(), Path(os.environ["CLONE"]).resolve()
GIT = ["git", "-C", str(CLONE)]
CHANGES = {"os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.link", "os.symlink", "os.chmod"}
STARTS = {"os.posix_spawn", "os.spawn", "os.system", "os.fork", "os.forkpty", "pty.spawn"}


def _inside(path):
    if isinstance(path, int):  # a file that is open already
        return True
    return Path(os.path.realpath(os.fsdecode(path))).is_relative_to(WORLD)


def _guard(event, args):
    if event == "subprocess.Popen":
        if [str(part) for part in args[1][:3]] != GIT:
            raise FileNotFoundError(errno.ENOENT, "no such program here", str(args[0]))
    elif event == "os.exec":
        # The one exec is this file again. git's own goes through subprocess.
        if args[0] != sys.executable or __file__ not in args[1]:
            raise FileNotFoundError(errno.ENOENT, "no such program here", str(args[0]))
    elif event in STARTS:
        raise PermissionError(errno.EPERM, f"{event} is refused here")
    elif event in ("socket.connect", "socket.getaddrinfo", "socket.sendto", "socket.bind"):
        raise ConnectionRefusedError(errno.ECONNREFUSED, "no network here")
    elif event == "os.kill":
        raise ProcessLookupError(errno.ESRCH, "no such process here")
    elif event == "open":
        path, _mode, flags = args
        writes = flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC)
        if writes and path != os.devnull and not _inside(path):
            raise PermissionError(errno.EACCES, "nothing may be written here", str(path))
    elif event in CHANGES and not _inside(args[0]):
        raise PermissionError(errno.EACCES, "nothing may be changed here", str(args[0]))


sys.dont_write_bytecode = True
sys.addaudithook(_guard)
# The one call that returns its error.
socket.socket.connect_ex = lambda _self, _address: errno.ECONNREFUSED
sys.path[:0] = [str(CLONE), str(CLONE / "src")]


def main():
    """Run the command in `sys.argv` and return its exit code."""
    from installer import cli, command, import_step, runner
    from tests.installer.test_cli import ALL_GOOD, Recorder, make_deps

    if not _inside(cli.__file__):
        raise RuntimeError(f"this isn't the clone's program: {cli.__file__}")
    old, rec = not hasattr(cli, "_load_the_program"), Recorder(state=ALL_GOOD)
    given = os.environ.get("EMBEDDINGTON_UPDATED_FROM")
    deps = make_deps(rec)
    deps["git_pull"] = lambda _c: runner.run([*GIT, "pull", "-q", "--ff-only", "--no-rebase"])
    deps["git_head"] = lambda: runner.run([*GIT, "rev-parse", "HEAD"]).out.strip()
    deps["git_has_commit"] = lambda sha: runner.run([*GIT, "cat-file", "-e", sha]).rc == 0
    deps["git_changed_files"] = lambda since: runner.run(
        [*GIT, "diff", "--name-only", since, "HEAD"]
    ).out.split()
    if old:  # the step in which an install with releases loads the first new file
        deps["run_import"] = import_step.run_import
    if sys.argv[1] == "install":  # that command loads this itself before it does anything
        from installer.engine import plan

        plan._runtime_holds = lambda _job, _choice: False  # nothing to wait for: it is there
    run = cli.main if os.environ["ENTRY"] == "setup" else command.main
    code = None
    try:
        code = run(sys.argv[1:], deps=deps)
    finally:
        ran = {"old": old, "argv": sys.argv[1:], "pid": os.getpid(), "code": code}
        ran |= {"since": given, "order": rec.order}
        with open(WORLD / "ran", "a", encoding="utf-8") as file:
            file.write(json.dumps(ran) + "\n")
    return code


if __name__ == "__main__":
    sys.exit(main())
