"""Best-effort record of which MCP clients have connected to the embeddington server.

The MCP server writes it on every initialize handshake (``<state dir>/mcp_clients.json``);
the installer reads it to tell whether Claude Desktop or Claude Code has actually reached
the server, not merely been configured. Stdlib-only plus ``consumer.state_paths``, so both
the server (which runs from a venv that does not install this package) and the installer
can import it.

Several installs can share one state folder, so an entry also says which of them answered:
``servers`` maps each clone's root to when it last did. An entry without it was written by
a server from before that, and can't tell; only `seen_by` and `names_a_gone_folder` read it.

Everything is advisory: writing never raises, and a missing, unreadable or corrupt file
reads as "no clients seen".
"""

import contextlib
import json
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from consumer import state_paths

CLIENTS_NAME = "mcp_clients.json"

# The installer's own handshake check (installer/mcp_smoke.py) identifies itself with this
# name. It is not a real client, so recording it would fake a "connected" entry.
# mcp_smoke.py cannot import this package and holds the same literal; a test pins them.
SMOKE_CLIENT_NAME = "embeddington-smoke"

# Client names and versions are self-reported by whatever connects, so the record is
# bounded: at most this many clients (the least recently seen are dropped), and names and
# versions cut to this many characters.
MAX_CLIENTS = 20
MAX_NAME_LENGTH = 100
# And at most this many installs per client.
MAX_SERVERS = 5

# Claude Desktop starts all its servers together. Each waits this many seconds at most for
# another one's write, asking again after every LOCK_POLL.
LOCK_WAIT = 0.2
LOCK_POLL = 0.01


def clients_path(env=None, home=None):
    """Where the record lives, following the same ladder as every other state file.

    Args:
        env: environment mapping (default: os.environ).
        home: home directory (default: Path.home()).

    Returns:
        ``<state dir>/mcp_clients.json``.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    return state_paths.resolve_state_dir(env, home) / CLIENTS_NAME


def read_clients(env=None, home=None):
    """The recorded clients, ``{name: {"last_seen": iso, "version": str | None, ...}}``.

    An entry may also hold ``servers``, which `seen_by` reads.

    Args:
        env: forwarded to `clients_path`.
        home: forwarded to `clients_path`.

    Returns:
        The mapping, or ``{}`` when the file is absent, unreadable or malformed.
    """
    try:
        data = json.loads(clients_path(env=env, home=home).read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, dict)}


def _time(stamp):
    """A recorded time as an aware datetime; unreadable ones sort as the oldest."""
    try:
        seen = datetime.fromisoformat(str(stamp))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)


def _bounded(items, keep, limit, stamp_of):
    """`items` cut to `limit`: `keep` plus the most recently seen others."""
    others = sorted(
        (key for key in items if key != keep),
        key=lambda key: _time(stamp_of(items[key])),
        reverse=True,
    )
    kept = {keep, *others[: limit - 1]}
    return {key: value for key, value in items.items() if key in kept}


def _servers(entry):
    """The installs an entry names, ``{clone root: iso}``; empty when it names none."""
    servers = entry.get("servers")
    return servers if isinstance(servers, dict) else {}


def same_folder(one, other):
    """Whether two paths lead to one folder, through symlinks and whatever the spelling.

    A Mac's disk doesn't tell upper from lower case, so the disk is asked. A folder that is
    gone can only be compared as it is written.

    Args:
        one: a path.
        other: another.

    Returns:
        True when they are the same folder.
    """
    try:
        return os.path.samefile(one, other)
    except (OSError, ValueError):
        return Path(one) == Path(other)


def is_gone(path):
    """Whether `path` surely isn't there. One that can't be looked at may still be.

    Args:
        path: a file or folder.

    Returns:
        True only when the system says that it doesn't exist.
    """
    try:
        os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return True
    except (OSError, ValueError):
        return False
    return False


def seen_by(entry, repo_root):
    """When this clone's server last answered a client, or when an unnamed server did.

    Args:
        entry: one client's entry from `read_clients`.
        repo_root: the clone root.

    Returns:
        ``(iso, True)`` when this clone answered; ``(last_seen, False)`` when the entry names
        no server at all, so it may have been this clone; None when only others answered.
    """
    servers = _servers(entry)
    if not servers:
        return str(entry.get("last_seen")), False
    stamps = [str(stamp) for root, stamp in servers.items() if same_folder(root, repo_root)]
    return (max(stamps, key=_time), True) if stamps else None


def names_a_gone_folder(entry):
    """Whether an install that an entry names is no longer in the folder it answered from.

    Args:
        entry: one client's entry from `read_clients`.

    Returns:
        True when one of the folders is gone, as after a move; False when the entry names
        none, or when a folder can't be looked into, since it may still be there.
    """
    return any(is_gone(root) for root in _servers(entry))


def _write(target, clients):
    """Replace the record in one step; what fails leaves the old one and no temp file."""
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".mcp_clients.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(json.dumps(clients) + "\n")
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def _locked(folder):
    """Hold `folder`'s own lock, so no file is added; without it after LOCK_WAIT or a failure."""
    fd = None
    try:
        # Here and not at the top: the record is still read and written where Python has none.
        import fcntl

        fd = os.open(folder, os.O_RDONLY)
        give_up = time.monotonic() + LOCK_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= give_up:
                    break
                time.sleep(LOCK_POLL)
    except Exception:  # noqa: BLE001, S110 — a write without the lock beats no write
        pass
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)


def record_client(name, version, *, server=None, env=None, home=None, now=None):
    """Record that ``name`` just connected. Atomic (tmp + rename); never raises.

    Servers that write at the same moment take turns, so neither's note is lost. One that
    can't get its turn soon writes anyway.

    The record stays bounded (see MAX_CLIENTS, MAX_SERVERS and MAX_NAME_LENGTH): names and
    versions are cut to length, and past a maximum the least recently seen others are dropped.

    Args:
        name: the client's self-reported name, e.g. "claude-ai".
        version: its self-reported version, or None.
        server: the root of the clone whose server answered, resolved. None writes an entry
            that names no server, as a server from before an update still does.
        env: forwarded to `clients_path`.
        home: forwarded to `clients_path`.
        now: datetime override (injected in tests).
    """
    if name == SMOKE_CLIENT_NAME:
        return
    try:
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        name = str(name)[:MAX_NAME_LENGTH]
        seen = stamp.replace(microsecond=0).isoformat()
        entry = {
            "last_seen": seen,
            "version": None if version is None else str(version)[:MAX_NAME_LENGTH],
        }
        target = clients_path(env=env, home=home)
        target.parent.mkdir(parents=True, exist_ok=True)
        with _locked(target.parent):
            clients = read_clients(env=env, home=home)
            if server is not None:
                servers = {**_servers(clients.get(name, {})), str(server): seen}
                entry["servers"] = _bounded(servers, str(server), MAX_SERVERS, lambda at: at)
            clients[name] = entry
            clients = _bounded(clients, name, MAX_CLIENTS, lambda other: other.get("last_seen"))
            _write(target, clients)
    except Exception:  # noqa: BLE001 — an advisory record must never fail the caller
        return
