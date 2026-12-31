"""Whether the containers that are there belong to this folder or to another copy of embeddington.

Compose names a project after its folder, and that is ``consumer`` in every copy. So for a second
copy on the same computer the first one's containers are its own, and ``docker compose up`` there
makes them again with the second copy's password and key: the first install then stops working.

Compose writes into each container which folder it was started from. That alone doesn't settle it,
because the folder can have been moved since. So a folder that holds the containers' password or
key owns them too, and one that isn't there any more owns nothing.

Nor does it when a second copy has taken them over already, as older versions let it. The first
install, whose password the data was stored with, must be able to take them back. It is the one on
record: a copy records itself only once it got through an install or an update.
"""

import json
import os
import subprocess
from pathlib import Path

from consumer import env_file, qdrant_key
from installer import install_record
from installer.errors import SetupError

_PROJECT = "com.docker.compose.project"
_FOLDER = f"{_PROJECT}.working_dir"
_SERVICE = "com.docker.compose.service"
_SERVICES = ("qdrant", "arango", "embed")
_COMPOSE_FILE = "docker-compose.yml"
_SECRETS = ("ARANGO_ROOT_PASSWORD", qdrant_key.KEY)
_ASK_TIMEOUT = 30


def require_own(run, consumer_dir):
    """Stop when starting the containers from this folder would take them from another copy.

    Stopped containers count as well: starting them from here would change them just the same.
    When it can't be told, nothing stops: the start itself then says what is wrong with the
    container runtime.

    Args:
        run: runner.run-compatible callable.
        consumer_dir: The folder with the compose file.

    Raises:
        SetupError: EMB-39, naming the other copy's folder.
    """
    here = Path(consumer_dir)
    there = _containers(run, here)
    others = [folder for folder in _folders(there) if not _same(folder, here) and _is_copy(folder)]
    if not others or _holds_their_secret(there, here / ".env") or _on_record(here):
        return
    other = others[0]
    raise SetupError(
        "EMB-39",
        f"The containers on this computer belong to another copy of embeddington, in "
        f"{other.parent}. Starting them from here would lock that copy out, so I left them alone.",
        f"If that copy works, use it, and delete this folder ({here.parent}) if you don't need it. "
        "Before you delete a copy, keep its consumer/.env: it can be the only place that has the "
        "password of your data. If that copy doesn't work, the page below says how to go on.",
    )


def _containers(run, here):
    """What the runtime says of this project's containers with a service name of ours, or []."""
    name = (
        os.environ.get("COMPOSE_PROJECT_NAME")
        or env_file.read_key(here / ".env", "COMPOSE_PROJECT_NAME")
        or here.name
    )
    try:
        listed = _asked(run, ["ps", "-a", "-q", "--filter", f"label={_PROJECT}={name}"])
        if not listed:
            return []
        said = _asked(run, ["inspect", "--format", "{{json .Config}}", *listed.split()])
        found = [json.loads(line) for line in said.splitlines() if line.strip()]
        return [one for one in found if (one.get("Labels") or {}).get(_SERVICE) in _SERVICES]
    except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
        return []


def _asked(run, words):
    """What ``docker`` printed, or "" when it failed."""
    asked = run(["docker", *words], timeout=_ASK_TIMEOUT, stdin_devnull=True)
    return asked.out if asked.rc == 0 else ""


def _folders(containers):
    """The folders they were started from, each once, in the runtime's order."""
    named = (one["Labels"].get(_FOLDER) for one in containers)
    return [Path(folder) for folder in dict.fromkeys(named) if folder]


def _same(folder, here):
    try:
        return os.path.samefile(folder, here)
    except OSError:
        return False


def _on_record(here):
    """Whether the last install or update that got through was this folder's."""
    recorded = install_record.recorded_install_path()
    return recorded is not None and _same(recorded, here.parent)


def _is_copy(folder):
    """Whether something could still be started from there. One we may not look into could."""
    try:
        os.stat(folder / _COMPOSE_FILE)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _holds_their_secret(containers, env_path):
    """Whether one of them was started with the password or the key in this folder's file."""
    lines = {line for one in containers for line in one.get("Env") or ()}
    ours = ((name, env_file.read_key(env_path, name)) for name in _SECRETS)
    return any(value and f"{name}={value}" in lines for name, value in ours)
