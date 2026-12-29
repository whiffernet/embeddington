"""Whether the databases answering on localhost are this install's own.

A tunnel to another server, or another project's container, answers on localhost just as this
install's databases do. One without a login takes our key for no key at all, so an update that
took such an answer for its own would write into somebody else's data. This is asked right
before anything is written; the preflight's port rows (`installer.preflight`) ask the cheaper
question, before an install starts.

On Linux two servers can't share a port, but on a Mac the container runtime publishes our port
from inside a virtual machine: our container can be running while localhost reaches a tunnel. So
"our container is running" isn't proof. Qdrant makes up a new id each time it starts and shows it
at ``/telemetry``; asked on localhost and again from inside our container, the ids match only
when both are the same server.
"""

import json
import subprocess
import time
from pathlib import Path

from installer import import_step, state
from installer.errors import SetupError

# What to do about a stranger on one of our ports, for the preflight's card and this module's.
FIX = (
    "Find what holds it and close it: usually a tunnel to another server (ssh -L), or another "
    "project's container. Then run this again."
)

_CANT_TELL_FIX = (
    "If the containers are still starting, wait a minute. Otherwise check that your container "
    "runtime is running and that `docker compose ps` answers in the consumer folder. Then run "
    "this again."
)

# From inside the container: its image has bash but no curl, so bash opens the connection. Its
# own exit code for "nothing listens here" tells a Qdrant still starting from a failed question.
# The key is the container's own, so it never shows in a command line.
_REFUSED_INSIDE = 7
_ASK_INSIDE = (
    f"exec 3<>/dev/tcp/127.0.0.1/6333 || exit {_REFUSED_INSIDE}; "
    r"printf 'GET /telemetry HTTP/1.0\r\nHost: localhost\r\napi-key: %s\r\n\r\n' "
    r'"${QDRANT__SERVICE__API_KEY:-}" >&3; cat <&3'
)
_NO_BASH = (126, 127)  # what `docker compose exec` returns when the image can't run it
_ASK_TIMEOUT = 15
# Eight seconds of pauses in all: an ArangoDB that was just recreated drops connections for a
# few seconds, and the update's own retry (cli._import_with_readiness_retry) waits five.
_TRIES = 5
_PAUSE_SECONDS = 2

_OURS, _ANOTHERS, _UNKNOWN, _NOBODY = "ours", "another's", "unknown", "nobody"
_pause = time.sleep


def require_ours(run, http_get, repo_root):
    """Stop unless what answers on Qdrant's and Arango's ports is this install's own.

    A store that isn't there (the connection is refused) passes: the steps that need it report
    that better. Anything else that can't be shown to be ours stops, a server too slow to
    answer included: a failed update can run again, but a write into somebody else's data
    can't be taken back.

    Args:
        run: runner.run-compatible callable.
        http_get: runner.http_get-compatible callable.
        repo_root: the clone root (its ``consumer/`` holds the compose file).

    Raises:
        SetupError: EMB-24, naming the port and whether it is a stranger's or unchecked.
    """
    for port, name, ask in (
        ("6333", "Qdrant", lambda: _whose_qdrant(run, http_get, repo_root)),
        ("8529", "ArangoDB", lambda: _whose_arango(http_get)),
    ):
        whose = _settled(ask)
        if whose == _ANOTHERS:
            raise _stranger(port, name)
        if whose == _UNKNOWN:
            raise SetupError(
                "EMB-24",
                f"I couldn't check that what is on port {port} is this install's {name}, so "
                "nothing was written to it.",
                _CANT_TELL_FIX,
            )


def _stranger(port, name):
    return SetupError(
        "EMB-24",
        f"The {name} answering on port {port} isn't this install's, so nothing was written to it.",
        FIX,
    )


def _settled(ask):
    """What ``ask`` says once it has had time to settle: our stores may be starting.

    Only "ours" ends the wait, or finding nobody there on the first try. A server that goes
    quiet later keeps what was said of it.
    """
    whose = _NOBODY
    for attempt in range(_TRIES):
        if attempt:
            _pause(_PAUSE_SECONDS)
        said = ask()
        if said == _OURS or whose == said == _NOBODY:
            return said
        if said != _NOBODY and whose != _ANOTHERS:
            whose = said
    return whose


def _whose_qdrant(run, http_get, repo_root):
    try:
        _status, body = http_get(f"{import_step.QDRANT_URL}/telemetry")
    except OSError as exc:
        return _NOBODY if refused(exc) else _UNKNOWN
    return _compare(_telemetry_id(body), run, repo_root)


def _whose_arango(http_get):
    """Ours always asks for the password (401). A server that doesn't would accept ours as well,
    so nothing later would notice; one that has another password refuses ours by itself."""
    try:
        status, _body = http_get(f"{import_step.ARANGO_URL}/_api/version")
    except OSError as exc:
        return _NOBODY if refused(exc) else _UNKNOWN
    if status == 401:
        return _OURS
    return _ANOTHERS if status == 200 else _UNKNOWN  # starting up (503), or no ArangoDB


def refused(exc):
    """Whether nothing listens there. A timeout doesn't say so: a slow tunnel times out too.

    Args:
        exc: What runner.http_get raised.
    """
    return isinstance(getattr(exc, "reason", exc), ConnectionRefusedError)


def _compare(host_id, run, repo_root):
    """Whose the server with ``host_id`` is, by what our own container says about itself."""
    try:
        asked = run(
            ["docker", "compose", "exec", "-T", "qdrant", "bash", "-c", _ASK_INSIDE],
            cwd=Path(repo_root) / "consumer",
            timeout=_ASK_TIMEOUT,
            stdin_devnull=True,
        )
    except subprocess.TimeoutExpired:
        return _UNKNOWN
    if asked.rc == 0:
        ours = _telemetry_id(asked.out.replace("\r\n", "\n").partition("\n\n")[2])
        return _OURS if host_id == ours else _ANOTHERS
    if asked.rc == _REFUSED_INSIDE:  # ours isn't listening yet, so it isn't what answered
        return _ANOTHERS
    services = state.running_services(run, repo_root)
    if services is None:
        return _UNKNOWN
    if "qdrant" not in services:
        return _ANOTHERS
    return _OURS if asked.rc in _NO_BASH else _UNKNOWN


def _telemetry_id(body):
    """The ``id`` in a ``/telemetry`` reply, or None when there is none."""
    try:
        return json.loads(body)["result"]["id"] or None
    except (ValueError, KeyError, TypeError):
        return None
