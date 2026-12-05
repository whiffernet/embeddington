"""Best-effort record of which MCP clients have connected to the embeddington server.

The MCP server writes it on every initialize handshake (``<state dir>/mcp_clients.json``);
the installer reads it to tell whether Claude Desktop or Claude Code has actually reached
the server, not merely been configured. Stdlib-only plus ``consumer.state_paths``, so both
the server (which runs from a venv that does not install this package) and the installer
can import it.

Everything is advisory: writing never raises, and a missing, unreadable or corrupt file
reads as "no clients seen".
"""

import json
import os
import tempfile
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
    """The recorded clients, ``{name: {"last_seen": iso, "version": str | None}}``.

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


def _seen_at(entry):
    """An entry's last_seen as an aware datetime; unreadable ones sort as the oldest."""
    try:
        seen = datetime.fromisoformat(str(entry.get("last_seen")))
    except (TypeError, ValueError):
        return datetime.min.replace(tzinfo=timezone.utc)
    return seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)


def _bounded(clients, keep):
    """`clients` cut to MAX_CLIENTS: `keep` plus the most recently seen others."""
    others = sorted(
        (name for name in clients if name != keep),
        key=lambda name: _seen_at(clients[name]),
        reverse=True,
    )
    kept = [keep, *others[: MAX_CLIENTS - 1]]
    return {name: clients[name] for name in clients if name in kept}


def record_client(name, version, *, env=None, home=None, now=None):
    """Record that ``name`` just connected. Atomic (tmp + rename); never raises.

    The record stays bounded (see MAX_CLIENTS and MAX_NAME_LENGTH): names and versions
    are cut to length, and past MAX_CLIENTS the least recently seen others are dropped.

    Args:
        name: the client's self-reported name, e.g. "claude-ai".
        version: its self-reported version, or None.
        env: forwarded to `clients_path`.
        home: forwarded to `clients_path`.
        now: datetime override (injected in tests).
    """
    if name == SMOKE_CLIENT_NAME:
        return
    try:
        stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        clients = read_clients(env=env, home=home)
        name = str(name)[:MAX_NAME_LENGTH]
        clients[name] = {
            "last_seen": stamp.replace(microsecond=0).isoformat(),
            "version": None if version is None else str(version)[:MAX_NAME_LENGTH],
        }
        clients = _bounded(clients, name)
        target = clients_path(env=env, home=home)
        target.parent.mkdir(parents=True, exist_ok=True)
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
    except Exception:  # noqa: BLE001 — an advisory record must never fail the caller
        return
