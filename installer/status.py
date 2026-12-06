"""One structured picture of an install: what is running, how fresh it is, who can reach it.

`collect_status` gathers it (read-only; it never starts, repairs or writes anything) and
`render_status` prints it for a person. ``embeddington status --json`` prints the same dict,
so its keys are a contract: ``schema`` is bumped when one is renamed or removed.

A field the machine cannot actually know says so ("unknown", None) instead of guessing:
a daemon that did not answer means the containers' state is unknown, not "down".
"""

import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

from installer import desktop, mcp_clients, mcp_env, update_record

STATUS_SCHEMA = 1
SCHEDULE_LABEL = "cron {time}"
_TIME_UNKNOWN = "cron (time unknown)"


def schedule_label(deps):
    """The nightly-update schedule as shown by status and doctor, or None when there is none.

    Args:
        deps: The step-function bundle (cron_present, cron_time).

    Returns:
        ``"cron HH:MM"`` with the time read from the crontab, ``"cron (time unknown)"`` when a
        line exists but its time isn't a plain hour and minute, or None with no line.
    """
    if not deps["cron_present"]():
        return None
    time = deps["cron_time"]()
    return SCHEDULE_LABEL.format(time=time) if time else _TIME_UNKNOWN


def _newest_seen(clients):
    """The latest ``last_seen`` across recorded clients, as it was written, or None."""
    newest, newest_at = None, None
    for entry in clients.values():
        raw = entry.get("last_seen")
        try:
            at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=timezone.utc)
        if newest_at is None or at > newest_at:
            newest, newest_at = str(raw), at
    return newest


def relative_time(stamp, now=None):
    """An ISO timestamp as a short phrase a person reads at a glance.

    Args:
        stamp: an ISO 8601 string (``Z`` or an offset; no offset is read as UTC), or None.
        now: datetime override (injected in tests); default is the current time.

    Returns:
        "just now" (under a minute, or a stamp slightly in the future), "N min ago",
        "N h ago", "yesterday" (24 to 48 hours) or "N days ago"; None when `stamp` is
        missing or isn't a time.
    """
    if not stamp:
        return None
    try:
        at = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    seconds = (current - at).total_seconds()
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    if seconds < 172800:
        return "yesterday"
    return f"{int(seconds // 86400)} days ago"


def _claude(deps, repo_root, env, home, platform):
    """The ``claude`` section: Claude Code and Desktop wiring, interpreter health, contact."""
    expected = mcp_env.mcp_python(repo_root)
    on_path = shutil.which("claude", path=env.get("PATH")) is not None
    registered = deps["registered_command"]() if on_path else None
    if not on_path:
        code = "not installed"
    else:
        code = "registered" if registered is not None else "not registered"

    python_ok = None
    if registered is not None:
        wired = Path(registered[0])
        python_ok = wired.exists() and wired == expected

    clients = mcp_clients.read_clients(env=env, home=home)
    return {
        "code": code,
        "desktop": desktop.desktop_status(home, platform, lambda: clients),
        "mcp_python": str(expected),
        "mcp_python_ok": python_ok,
        "last_connected": _newest_seen(clients),
    }


def collect_status(deps, *, run, repo_root, env=None, home=None, platform=None):
    """Gather the install's status without changing anything.

    Args:
        deps: the step-function bundle (needs detect_state, read_update_record,
            cron_present, registered_command).
        run: runner.run-compatible callable (for the clone's version).
        repo_root: the clone root.
        env: environment mapping (default: os.environ).
        home: home directory (default: Path.home()).
        platform: `sys.platform`-style name (default: sys.platform); Claude Desktop is
            reported only on macOS.

    Returns:
        A JSON-serializable dict with keys schema, install_path, version, stack, updates,
        claude and fix (a list of plain-language next steps, empty when all is well).
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    platform = sys.platform if platform is None else platform
    repo_root = Path(repo_root)

    st = deps["detect_state"](None)
    if not st.docker_present:
        docker = "not installed"
    else:
        docker = "running" if st.docker_reachable else "not answering"

    def service(name):
        # Per service, from the running set; unknown when we could not ask at all.
        if not (st.docker_reachable and st.services_known):
            return "unknown"
        return "running" if name in st.services else "down"

    qdrant, arango, embed = service("qdrant"), service("arango"), service("embed")
    # Only readable with the stack up; elsewhere False would mean "empty", which we don't know.
    stores_populated = (
        st.stores_populated
        if (qdrant, arango) == ("running", "running") and st.stores_read
        else None
    )

    record = deps["read_update_record"]()
    tier, days = update_record.staleness(record)
    updates = {
        "last": (record or {}).get("at"),
        "tier": tier,
        "days": days,
        "schedule": schedule_label(deps),
    }

    claude = _claude(deps, repo_root, env, home, platform)

    fix = []
    if not st.docker_present:
        fix.append(
            "Install Docker (OrbStack, Docker Desktop or Colima), then run: embeddington start"
        )
    elif not st.docker_reachable:
        fix.append("Start Docker, then run: embeddington start")
    elif "down" in (qdrant, arango, embed):
        fix.append("Bring the stack up with: embeddington start")
    if stores_populated is False:
        fix.append("The graph looks empty. Run: embeddington-setup (choose Repair)")
    if tier in ("stale", "very-stale"):
        fix.append(f"Updates are {days} days old. Run: embeddington update")
    if claude["mcp_python_ok"] is False:
        fix.append(
            "Claude points at a different or missing Python for the server. "
            "Run: embeddington update"
        )
    if claude["desktop"] == "not wired":
        fix.append(f"To use the graph from Claude Desktop too, run: {desktop.OFFER_COMMAND}")

    return {
        "schema": STATUS_SCHEMA,
        "install_path": str(repo_root),
        "version": update_record.clone_version(repo_root, run),
        "stack": {
            "docker": docker,
            "qdrant": qdrant,
            "arango": arango,
            "embed": embed,
            "stores_populated": stores_populated,
        },
        "updates": updates,
        "claude": claude,
        "fix": fix,
    }


def _mark(value):
    if value in ("running", "registered") or value.startswith("connected"):
        return "[green]✓[/green]"
    if value in ("down", "not answering", "not installed", "not registered", "not wired"):
        return "[red]✗[/red]"
    return "[yellow]?[/yellow]"


def render_status(console, status, now=None):
    """Print a status dict for a person. Times read as "25 min ago"; `--json` keeps the ISO.

    Args:
        console: rich Console.
        status: the dict `collect_status` returned.
        now: datetime override for the relative times (injected in tests).
    """
    stack, updates, claude = status["stack"], status["updates"], status["claude"]
    console.print(
        f"[bold]embeddington[/bold] {status['version']}  [dim]{status['install_path']}[/dim]"
    )
    console.print(
        f"  Stack:    docker {_mark(stack['docker'])} {stack['docker']}  ·  "
        f"qdrant {_mark(stack['qdrant'])}  ·  arango {_mark(stack['arango'])}  ·  "
        f"embed {_mark(stack['embed'])} {stack['embed']}"
    )
    if stack["stores_populated"] is None:
        graph = "not checked (the stores couldn't be read)"
    else:
        graph = "populated" if stack["stores_populated"] else "empty"
    console.print(f"  Graph:    {graph}")
    if updates["last"]:
        age = relative_time(updates["last"], now)
        if age is None:
            age = f"{updates['days']}d ago" if updates["days"] is not None else "at an unknown time"
        console.print(f"  Updates:  last ran {age} ({updates['tier']})")
    else:
        console.print("  Updates:  no successful run recorded yet")
    console.print(f"  Schedule: {updates['schedule'] or 'not scheduled'}")
    console.print(f"  Claude Code: {_mark(claude['code'])} {claude['code']}")
    if claude["desktop"] != "unsupported":  # no Claude Desktop on this platform: say nothing
        desktop_state = claude["desktop"]
        if desktop_state.startswith("connected "):
            when = relative_time(desktop_state.removeprefix("connected "), now)
            desktop_state = f"connected {when}" if when else "connected"
        console.print(f"  Claude Desktop: {_mark(claude['desktop'])} {desktop_state}")
    if claude["last_connected"]:
        when = relative_time(claude["last_connected"], now) or claude["last_connected"]
        console.print(f"  Last client connection: {when}")
    for line in status["fix"]:
        console.print(f"  [yellow]→ {line}[/yellow]")
