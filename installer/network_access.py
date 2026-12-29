"""Who can connect to the stores: only this computer, or other computers on the network too.

The search model has no login, and what Qdrant and ArangoDB are asked and answer, their key
and password included, crosses the network unencrypted. So ``consumer/docker-compose.yml``
publishes the ports on this computer's own address unless ``consumer/.env`` says otherwise.
That line is the setting; what the running containers really do is asked of compose, because
the two differ until the containers are recreated.

An install made before ports were local-only has no such line, and its ports close with the
next update, which may run at night with nobody watching. `notice` is what tells its owner,
from then until they choose.
"""

import ipaddress
import json
import subprocess

from consumer import env_file

BIND_KEY = "EMBEDDINGTON_BIND_ADDRESS"
THIS_COMPUTER = "127.0.0.1"
EVERY_COMPUTER = "0.0.0.0"
SETTING = "stack.network_access"
SET_COMMAND = f"embeddington settings set {SETTING}"
ADDRESSES = {"on": EVERY_COMPUTER, "off": THIS_COMPUTER}

_PS_TIMEOUT = 20


def _is_this_computer(address):
    """Whether an address is loopback. Anything unreadable isn't: never claim it is closed."""
    try:
        return ipaddress.ip_address(address).is_loopback
    except ValueError:
        return False


def setting(env_path):
    """What ``consumer/.env`` says about other computers connecting.

    Args:
        env_path: Path to ``consumer/.env``.

    Returns:
        ``"on"`` or ``"off"``, or None when the file has no such line (the ports are then
        local-only: the compose file's default).
    """
    address = env_file.read_key(env_path, BIND_KEY)
    if address is None:
        return None
    return "off" if _is_this_computer(address) else "on"


def compose_env(environ, env_path):
    """The environment ``docker compose up`` gets: ours, with the address already decided.

    Compose reads more spellings of the line than `setting` does (``export``, spaces, a
    second line further down) and prefers an exported value to the file's. So it is handed
    the address `setting` was read from: the ports never open on a line we call closed.

    Args:
        environ: The environment to start from. It isn't changed.
        env_path: Path to ``consumer/.env``.

    Returns:
        A new dict. A value that isn't a plain address is left for compose to read from the
        file: `setting` says "on" for it, so nothing is claimed to be closed.
    """
    env = {key: value for key, value in environ.items() if key != BIND_KEY}
    address = env_file.read_key(env_path, BIND_KEY) or THIS_COMPUTER
    try:
        ipaddress.ip_address(address)
    except ValueError:
        return env
    return {**env, BIND_KEY: address}


def _published(text):
    """The host addresses in ``docker compose ps --format json``'s output.

    Compose prints one JSON object per line; versions before 2.21 print one array.

    Raises:
        ValueError, TypeError, AttributeError, KeyError: for output of another shape.
    """
    lines = [json.loads(line) for line in text.splitlines() if line.strip()]
    rows = [row for one in lines for row in (one if isinstance(one, list) else [one])]
    ports = [port for row in rows for port in row["Publishers"] or []]
    return [port.get("URL") or EVERY_COMPUTER for port in ports if port.get("PublishedPort")]


def open_to_network(run, consumer_dir):
    """Whether this install's running containers accept connections from other computers.

    Args:
        run: runner.run-compatible callable.
        consumer_dir: Path where docker-compose.yml is located.

    Returns:
        True when any port is published beyond this computer, False when none is, or None
        when nothing is published or compose couldn't say.
    """
    try:
        ps = run(
            ["docker", "compose", "ps", "--format", "json"], cwd=consumer_dir, timeout=_PS_TIMEOUT
        )
        addresses = _published(ps.out) if ps.rc == 0 else []
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, AttributeError, KeyError):
        return None
    if not addresses:
        return None
    return not all(_is_this_computer(address) for address in addresses)


def who_can_connect(is_open):
    """`open_to_network`'s True or False in a few words, for status and the health check."""
    return "other computers can connect too" if is_open else "only this computer can connect"


def notice(env_path, *, chosen, is_open):
    """What to tell the owner of an older install whose ports have closed, or None.

    Args:
        env_path: Path to ``consumer/.env``. A new install's has the line already.
        chosen: The saved ``stack.network_access`` setting, or None when nobody has chosen.
        is_open: What `open_to_network` said. Only False will do: containers that aren't
            running may come back with the open ports they were made with.

    Returns:
        The text, or None when there is nothing to tell (yet).
    """
    if chosen or is_open is not False or not env_path.exists() or setting(env_path) is not None:
        return None
    return (
        "Only this computer can connect to embeddington's databases now. If you use them "
        f"from another computer, run: {SET_COMMAND} on. To keep it this way and hide this "
        f"notice, run: {SET_COMMAND} off"
    )


def still_open(env_path, *, is_open):
    """The fix line for containers that other computers reach against the setting, or None.

    Args:
        env_path: Path to ``consumer/.env``.
        is_open: What `open_to_network` said.

    Returns:
        The text, or None when they do as the setting says or that isn't known.
    """
    if not is_open or setting(env_path) == "on":
        return None
    return (
        "Other computers can still connect to embeddington's databases, though they "
        "shouldn't be able to. To close that, run: embeddington start"
    )
