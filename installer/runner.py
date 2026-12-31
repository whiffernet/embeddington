"""Thin, injectable wrappers around subprocess and HTTP.

Every module takes `run` and/or `http_get` as parameters so tests inject fakes; these
are the only production implementations, and the only places the installer touches
subprocess or the network directly.
"""

import contextlib
import http.client
import json
import os
import signal
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass

from consumer import qdrant_key

# What `run` raises when its ``timeout`` is over, for callers that keep off subprocess.
TimeoutExpired = subprocess.TimeoutExpired

# Seconds a program gets to clean up behind itself before its whole group is killed.
_GRACE = 2


@dataclass(frozen=True)
class RunResult:
    """Result of a subprocess execution."""

    rc: int
    out: str
    err: str


def run(
    cmd,
    *,
    cwd=None,
    env=None,
    timeout=None,
    stream=False,
    stdin_devnull=False,
    own_session=False,
    errors=None,
    exact=False,
    among=None,
):
    """Run a command and return a RunResult.

    Args:
        cmd: argv list (never a shell string).
        cwd: working directory.
        env: environment mapping (default: inherit).
        timeout: seconds before subprocess.TimeoutExpired propagates.
        stream: when True, the child inherits stdout/stderr (live output for long
            builds); out/err come back empty.
        stdin_devnull: when True, the child gets /dev/null on stdin instead of inheriting
            the wizard's terminal. Required for probing a stdio server: it would otherwise
            block reading a request that is never coming, and hang the installer.
        own_session: when True, the child has no terminal to ask anything on, and when an
            exception (the timeout, Ctrl-C) ends the wait, all it started ends with it.
        among: with ``own_session``, the `Readings` this program is one of. They can end it.
        errors: what to do with output that can't be decoded, as for ``bytes.decode``
            (default: raise UnicodeDecodeError).
        exact: when True, line ends in the output stay as the program wrote them;
            otherwise each becomes ``\\n``.

    Returns:
        RunResult(rc, out, err).

    Raises:
        Left: whoever ``among`` belongs to has left.
    """
    # [CRITIC] A missing executable must be a RESULT, not an exception: subprocess.run
    # raises FileNotFoundError when the binary is absent, which would crash the wizard
    # with a traceback on any box without docker/crontab/git — the exact machines the
    # docker ladder and friendly EMB codes exist for.
    try:
        stdin = subprocess.DEVNULL if stdin_devnull else None
        how = {} if exact else {"text": True, "errors": errors}
        if own_session:
            pipe = None if stream else subprocess.PIPE
            readings = Readings() if among is None else among
            readings.go_on()
            with _Leader(
                cmd,
                cwd=cwd,
                env=env,
                stdin=stdin,
                stdout=pipe,
                stderr=pipe,
                start_new_session=True,
                **how,
            ) as proc:
                try:
                    readings.add(proc)
                    readings.go_on()  # they may have been ended while this one was starting
                    out, err = proc.communicate(timeout=timeout)
                    readings.go_on()  # half an answer, when they were ended meanwhile
                except BaseException:
                    if proc.ask_to_end():
                        _finish([proc])
                    else:
                        proc.wait()  # it is over, or `Readings.end` is ending it
                    raise
                finally:
                    readings.remove(proc)
            return _result(proc.returncode, out, err, errors)
        if stream:
            proc = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout, stdin=stdin)
            return RunResult(proc.returncode, "", "")
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            timeout=timeout,
            stdin=stdin,
            capture_output=True,
            **how,
        )
        return _result(proc.returncode, proc.stdout, proc.stderr, errors)
    except FileNotFoundError:
        return RunResult(127, "", f"command not found: {cmd[0]}")


def _result(rc, out, err, errors):
    """A RunResult of what a program wrote: text, bytes still to decode, or nothing."""
    out, err = (
        said.decode("utf-8", errors or "strict") if isinstance(said, bytes) else said or ""
        for said in (out, err)
    )
    return RunResult(rc, out, err)


def in_time(ask, otherwise):
    """What ``ask()`` returns, or ``otherwise`` when a time limit ended what it ran.

    For what only looks. Without a limit on its ``run``, `ask` is waited for as ever.

    Args:
        ask: Callable without arguments.
        otherwise: What to go on with when nothing is known.

    Returns:
        One of the two.
    """
    try:
        return ask()
    except TimeoutExpired:
        return otherwise


class Left(BaseException):
    """Whoever asked for a reading has left, so nobody wants the answer.

    Not an Exception: a reading goes on without an answer it couldn't get, and this one has to end.
    """


class Readings:
    """The programs that were started only to read for one asker, while they run.

    When the asker leaves, `end` ends them, and no other one starts. A program that changes
    something is never put here.
    """

    def __init__(self):
        self._lock = threading.Lock()  # never held while something is started or waited for
        self._running = set()
        self._left = False

    def go_on(self):
        """Do nothing, unless the asker has left.

        Raises:
            Left: It has.
        """
        if self._left:
            raise Left

    def add(self, proc):
        """Take in a program that has just started (`run` does this)."""
        with self._lock:
            self._running.add(proc)

    def remove(self, proc):
        """Let go of a program that is over (`run` does this)."""
        with self._lock:
            self._running.discard(proc)

    def end(self, *, now=False):
        """End them all with what they started, and let no other one start. Doesn't wait.

        They are asked first, and killed after `_GRACE` seconds. Calling it again is fine.

        Args:
            now: Kill them at once, also those that were asked before.
        """
        with self._lock:
            self._left = True
            running = list(self._running)
        if now:
            for proc in running:
                proc.kill_group()
            return
        asked = [proc for proc in running if proc.ask_to_end()]
        if asked:
            # Not a daemon: this process must not end before the last of them has.
            threading.Thread(target=_finish, args=(asked,), name="end-readings").start()


class _Leader(subprocess.Popen):
    """A program that leads a session, and so a process group, of its own.

    Once a program's end has been taken note of, the system may give its number, which is its
    group's too, to a stranger. So that and the signals happen under one lock, and between the
    first signal and the last the end isn't taken note of.
    """

    def __init__(self, *args, **how):
        self._number = threading.Lock()
        self._ending = False
        super().__init__(*args, **how)

    def _wait(self, timeout):
        """What every wait of `subprocess.Popen` comes down to, those after a Ctrl-C included."""
        deadline = None if timeout is None else time.monotonic() + timeout
        pause = 0.0005
        while not self._over():
            left = 0.05 if deadline is None else deadline - time.monotonic()
            if left <= 0:
                raise TimeoutExpired(self.args, timeout)
            pause = min(pause * 2, left, 0.05)
            time.sleep(pause)
        return self.returncode

    def _over(self):
        with self._number:
            return not self._ending and self.poll() is not None

    def ask_to_end(self):
        """Send the group SIGTERM, so git clears its lock files; `kill_group` has to follow.

        Returns:
            False when there is nothing to do: it is over, or somebody else is ending it.
        """
        with self._number:
            if self._ending or self.returncode is not None:
                return False
            self._ending = True
            self._signal_group(signal.SIGTERM)
            return True

    def kill_group(self):
        """Kill whatever of the group is left. Does nothing once the program is over."""
        with self._number:
            if self.returncode is None:
                self._signal_group(signal.SIGKILL)
            self._ending = False

    def has_ended(self):
        """Whether the program itself has ended, without taking note of it."""
        with self._number:
            if self.returncode is not None:
                return True
            if hasattr(os, "waitid"):
                how = os.WEXITED | os.WNOHANG | os.WNOWAIT
                try:
                    return os.waitid(os.P_PID, self.pid, how) is not None
                except ChildProcessError:  # the system took note of it by itself
                    return self.poll() is not None
            # A Mac before Python 3.13. There a group in which nothing runs refuses signals.
            try:
                os.killpg(self.pid, 0)
            except (ProcessLookupError, PermissionError):
                return True
            return False

    def _signal_group(self, signum):
        # macOS says EPERM, not ESRCH, for a group in which nothing runs any more.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(self.pid, signum)


def _finish(asked):
    """Kill each group that was asked to end: once its program has ended, or the time is over."""
    left = list(asked)
    deadline = time.monotonic() + _GRACE
    try:
        while left and time.monotonic() < deadline:
            for proc in [proc for proc in left if proc.has_ended()]:
                proc.kill_group()
                left.remove(proc)
            if left:
                time.sleep(0.02)
    finally:
        for proc in left:
            proc.kill_group()


def http_get(url, timeout=5):
    """GET a URL; return (status, body). HTTP error statuses return, only network fails raise.

    This install's own Qdrant is asked with its key (`consumer.qdrant_key`).

    Returns:
        (status_code, body_text). A 401/404/500 comes back as its status — reachability
        and rejection are different answers here.

    Raises:
        OSError / urllib.error.URLError: connection refused, DNS failure, timeout, or an
            answer that isn't HTTP.
    """
    request = urllib.request.Request(url)
    for name, value in qdrant_key.own_headers(url).items():
        request.add_unredirected_header(name, value)
    return _answer(request, timeout)


def http_post(url, document, timeout=5):
    """POST a document as JSON; return (status, body), like `http_get`.

    Args:
        url: where to send it.
        document: what `json.dumps` takes.
        timeout: seconds of silence before it is given up.

    Returns:
        (status_code, body_text), also for an HTTP error status.

    Raises:
        TimeoutError: something listens there and didn't answer in time.
        OSError: any other failure to get an HTTP answer.
    """
    request = urllib.request.Request(
        url, data=json.dumps(document).encode(), headers={"Content-Type": "application/json"}
    )
    return _answer(request, timeout)


def _answer(request, timeout):
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", errors="replace")
    except http.client.HTTPException as exc:  # it answered, but not in HTTP (an SSH server, say)
        raise OSError(f"no HTTP answer: {type(exc).__name__}") from exc
