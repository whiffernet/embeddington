"""Thin, injectable wrappers around subprocess and HTTP.

Every module takes `run` and/or `http_get` as parameters so tests inject fakes; these
are the only production implementations, and the only places the installer touches
subprocess or the network directly.
"""

import http.client
import json
import subprocess
import urllib.error
import urllib.request
from dataclasses import dataclass

from consumer import qdrant_key

# What `run` raises when its ``timeout`` is over, for callers that keep off subprocess.
TimeoutExpired = subprocess.TimeoutExpired


@dataclass(frozen=True)
class RunResult:
    """Result of a subprocess execution."""

    rc: int
    out: str
    err: str


def run(cmd, *, cwd=None, env=None, timeout=None, stream=False, stdin_devnull=False):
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

    Returns:
        RunResult(rc, out, err).
    """
    # [CRITIC] A missing executable must be a RESULT, not an exception: subprocess.run
    # raises FileNotFoundError when the binary is absent, which would crash the wizard
    # with a traceback on any box without docker/crontab/git — the exact machines the
    # docker ladder and friendly EMB codes exist for.
    try:
        stdin = subprocess.DEVNULL if stdin_devnull else None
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
            text=True,
        )
        return RunResult(proc.returncode, proc.stdout, proc.stderr)
    except FileNotFoundError:
        return RunResult(127, "", f"command not found: {cmd[0]}")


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
