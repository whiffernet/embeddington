"""One structured picture of an install: what is running, how fresh it is, who can reach it.

`collect_status` gathers it (read-only; it never starts, repairs or writes anything) and
`render_status` prints it for a person. ``embeddington status --json`` prints the same dict,
so its keys are a contract: ``schema`` is bumped when one is renamed or removed.

A field the machine cannot actually know says so ("unknown", None) instead of guessing:
a daemon that did not answer means the containers' state is unknown, not "down". The same goes
for a program that ran out of the time limit a caller's ``run`` can have, and ``fix`` doesn't
take it for missing. `installer.engine.bundle.status_document` reads with such limits.
"""

import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from rich.markup import escape

from consumer import state_paths
from installer import (
    background,
    claude_step,
    desktop,
    docker_case,
    mcp_clients,
    mcp_env,
    network_access,
    update_record,
    windows_claude,
)
from installer.engine.release_health import RUNNING, UNFINISHED, lines
from installer.runner import in_time

STATUS_SCHEMA = 1
_NO_NEW_CODE = "The last update couldn't bring new code. "
SCHEDULE_LABEL = "{name} {time}"
_TIME_UNKNOWN = "{name} (time unknown)"


UNKNOWN_SCHEDULE = "unknown"


def schedule_label(deps):
    """The nightly-update schedule as shown by status and doctor, or None when there is none.

    Args:
        deps: The step-function bundle (cron_time, scheduler, schedule_unknown).

    Returns:
        ``"cron HH:MM"``, ``"launchd HH:MM"`` or ``"task-scheduler HH:MM"``, with ``(time
        unknown)`` when the schedule doesn't have one plain hour and minute; ``"unknown"`` when
        it couldn't be read, or None with no schedule.
    """
    name = deps["scheduler"]()
    if name is None:
        return UNKNOWN_SCHEDULE if deps["schedule_unknown"]() else None
    if name == UNKNOWN_SCHEDULE:
        return name
    time = deps["cron_time"]()
    return (SCHEDULE_LABEL if time else _TIME_UNKNOWN).format(name=name, time=time)


def _newest_seen(clients, repo_root):
    """The latest connection across recorded clients, as it was written, or None.

    One that only another install answered doesn't count; one that names no server does.
    """
    newest, newest_at = None, None
    for entry in clients.values():
        seen = mcp_clients.seen_by(entry, repo_root)
        at = None if seen is None else update_record.read_time(seen[0])
        if at is None:
            continue
        if newest_at is None or at > newest_at:
            newest, newest_at = seen[0], at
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
    at = update_record.read_time(stamp)
    if at is None:
        return None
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


def _docker_fix(st):
    """The next step while docker can't be used: `docker_case.words`, where they say more."""
    case = st.docker_case
    if not st.docker_present and (case is None or case.way == docker_case.INSTALL):
        return "Install Docker (OrbStack, Docker Desktop or Colima), then run: embeddington start"
    if case is None or not case.says_more:
        return "Start Docker, then run: embeddington start"
    if case.way == docker_case.JOIN_GROUP:  # there is nothing to start
        return " ".join(docker_case.words(case))
    return " ".join(docker_case.advice(case, "run: embeddington start")).removesuffix(".")


def _claude(deps, run, repo_root, env, home, platform):
    """The ``claude`` section: Claude Code and Desktop wiring, interpreter health, contact."""
    expected = mcp_env.mcp_python(repo_root)
    found = claude_step.linux_claude(
        lambda name: shutil.which(name, path=env.get("PATH")), platform=platform
    )
    on_path = found is not None
    late = object()
    registered = in_time(deps["registration"], late) if on_path else None
    if not on_path:
        code = "not installed"
    elif registered is late:
        code, registered = "unknown", None
    else:
        code = "registered" if registered is not None else "not registered"

    python_ok = None
    if registered is not None:
        wired = Path(registered.command)
        python_ok = wired.exists() and mcp_env.is_own_python(wired, repo_root)

    clients = mcp_clients.read_clients(env=env, home=home)
    desktop_state = desktop.desktop_status(home, platform, lambda: clients, repo_root)
    claude = {
        "code": code,
        "code_connected": registered.connected if registered is not None else None,
        "code_settings": claude_step.settings_file(env, home),
        "desktop": desktop_state,
        "mcp_python": str(expected),
        "mcp_python_ok": python_ok,
        "last_connected": _newest_seen(clients, repo_root),
    }
    if desktop_state.startswith("connected"):
        claude["desktop_server"] = desktop.desktop_server(lambda: clients, repo_root)
    where = {"platform": platform, "env": env, "home": home}
    on_windows = windows_claude.state(run, repo_root, clients=clients, **where)
    if on_windows is not None:
        claude["windows"] = on_windows
    return claude


def _read_line(path):
    """A one-line file's text, or None when it is missing, empty or unreadable."""
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _releases(env, home):
    """The ``releases`` section, or None for an install with no release state and no backups.

    ``install`` is ``"releases"`` with a release state and ``"single-release"`` without one
    (backups only); ``held`` is None when the release state can't be read. A failure is listed under
    ``repeated_failures`` once a release has failed the same way two runs in a row (R34), with
    its EMB ``code`` and the failure's ``error_class`` (R90);
    ``kept`` lists every migrate backup and drop journal still on disk, including one an
    undo kept and one no state names, so a person can see what takes space.
    ``pending_adds`` names the releases an interrupted fresh install chose and doesn't hold
    yet (R84); an install that has them is a releases install even before one is held.
    """
    # Imported on use, as in installer.state: the release engine is needed only when a
    # status is collected.
    from consumer.releases import drop
    from consumer.releases import state as release_state
    from consumer.releases.errors import ReleaseStateError
    from installer import pending_adds
    from installer.engine.release_cards import outcome_code
    from installer.engine.release_verbs import kept_backups

    state_dir = state_paths.resolve_state_dir(env, home)
    try:
        kept = kept_backups(drop.backups_dir(state_dir))
    except OSError:  # a folder that can't be listed hides nothing the doctor would fix
        kept = []
    has_state = release_state.state_path(state_dir).exists()
    still_to_add = pending_adds.read(state_dir)
    if not has_state and not kept and not still_to_add:
        return None
    doc = {
        "install": "releases" if has_state or still_to_add else "single-release",
        "held": [],
        "default": None,
        "newest": None,
        "repeated_failures": [],
        "kept": kept,
        "pending_adds": still_to_add,
    }
    if not has_state:
        return doc
    try:
        loaded = release_state.load(state_dir)
    except ReleaseStateError:
        return {**doc, "held": None}
    if loaded is None:  # removed since the check above
        return doc
    held = sorted(loaded.held)
    # A run that added a release but couldn't rewrite the record leaves its name there (NB2).
    doc["pending_adds"] = [n for n in still_to_add if n not in loaded.held]
    failures = []
    for name in held:
        last = loaded.held[name].last_update or {}
        repeats = last.get("repeats")
        if last.get("outcome") == "failed" and isinstance(repeats, int) and repeats > 1:
            error_class, module = last.get("error_code"), last.get("error_module")
            failures.append(
                {
                    "release": name,
                    # The EMB code, as `releases list` and the live card give it (R90).
                    "code": outcome_code(str(error_class), str(module) if module else None)
                    if error_class
                    else None,
                    "error_class": error_class,
                    "message": last.get("message"),
                    "repeats": repeats,
                }
            )
    return {
        **doc,
        "held": held,
        "default": loaded.default_release,
        "newest": _read_line(state_dir / "newest_release"),
        "repeated_failures": failures,
    }


def _run(env, home):
    """The ``run`` section: the last background run, or None when there never was one."""
    run = background.read(state_paths.resolve_state_dir(env, home))
    if run and run["result"]:
        # The run's own picture is older than this one, and says "running" about itself.
        run["result"] = {k: v for k, v in run["result"].items() if k != "status"}
    return run


def _ended(run):
    """When this background run ended, or None when that can't be told.

    A stopped run wrote no end, so it is the last time its steps were written: a history
    entry of its own began before that, a later run after it.
    """
    if run["state"] != "stopped":
        return update_record.read_time(run["finished_at"], zoneless=None)
    # The state folder is the journal's, whose path the document carries.
    steps = background.place_in(Path(run["log"]).parent) / "progress.jsonl"
    try:
        return datetime.fromtimestamp(steps.stat().st_mtime, timezone.utc)
    except OSError:
        return None


def _superseded(run):
    """True when an install or update that began after this background run ended went well.

    The history, not ``updates.last``: that is written part way, by runs that then fail too.
    """
    from installer.engine import history  # the engine is needed only here

    ended = _ended(run)
    if ended is None:
        return False
    # The history is beside the journal, whose path the document carries.
    for entry in history.read(Path(run["log"]).parent, limit=history.KEEP):
        at = update_record.read_time(entry.get("at"), zoneless=None)
        if entry.get("ok") is not True or at is None:
            continue
        try:
            began = at - timedelta(seconds=entry["seconds"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if began > ended:
            return True
    return False


def ports_notice(env_path, env, home, is_open):
    """The text that tells an older install's owner that its ports closed, or None.

    Args:
        env_path: Path to ``consumer/.env``.
        env / home: What the state directory (so the saved settings) resolves from.
        is_open: What `network_access.open_to_network` said.

    Returns:
        The text, or None once they have chosen, or when there is nothing to tell.
    """
    from installer.engine import settings  # the engine is needed only here

    chosen = settings.chosen(state_paths.resolve_state_dir(env, home), network_access.SETTING)
    return network_access.notice(env_path, chosen=chosen, is_open=is_open)


def _notices(env_path, env, home, is_open):
    """The ``notices`` section: news that needs no fixing, each ``{"id", "text"}``."""
    text = ports_notice(env_path, env, home, is_open)
    return [{"id": "local-ports", "text": text}] if text else []


def _code_stuck(deps, env):
    """What keeps new code out since the last update, and the line about it for ``fix``."""
    from installer.engine import edits_change

    found = in_time(deps["own_edits"], None)
    if found is None:
        return "unknown", f"{_NO_NEW_CODE}To see why, run: embeddington news"
    count, waiting, why = found
    if count:
        return "edits", f"{edits_change.keep_out(count)} {edits_change.advice(waiting, env)}"
    halfway = None if why else in_time(deps["halfway_line"], None)
    if halfway:
        return "other", halfway
    todo = "see why, run: embeddington news" if why else "try again, run: embeddington update"
    return "other", f"{_NO_NEW_CODE}To {todo}"


def code_line(status):
    """The line of a status document's ``fix`` that says why there is no new code.

    Args:
        status: The status document (any type).

    Returns:
        The line, or None when the last update brought what there was.
    """
    from installer.engine import code_news, edits_change

    fix = status.get("fix") if isinstance(status, dict) else None
    starts = (edits_change.OWN_EDITS, _NO_NEW_CODE, code_news.STOPPED)
    lines = (line for line in (fix or []) if isinstance(line, str) and line.startswith(starts))
    return next(lines, None)


def collect_status(deps, *, run, repo_root, env=None, home=None, platform=None):
    """Gather the install's status without changing anything.

    Args:
        deps: the step-function bundle (needs detect_state, read_update_record, own_edits,
            halfway_line, unsure_line, cron_time, scheduler, registration, network_open).
        run: runner.run-compatible callable (for the clone's version).
        repo_root: the clone root.
        env: environment mapping (default: os.environ).
        home: home directory (default: Path.home()).
        platform: what `context.this_platform` says (default: that); ``claude.desktop`` is
            reported only on "darwin", and ``claude.windows`` only on "wsl2".

    Returns:
        A JSON-serializable dict with keys schema, install_path, version, stack, updates,
        claude, fix (a list of plain-language next steps, empty when all is well),
        notices (news that needs no fixing) and run (the last background run, or None), plus
        ``claude.desktop_server`` ("this install" or "unknown") while Desktop is connected,
        ``claude.windows`` inside WSL2 (see `windows_claude.state`),
        ``updates.code_stuck`` while the last update couldn't bring new code ("edits" when only
        the person's own edits stop it, "unknown" when git didn't say in time, else "other"),
        and ``releases`` (held, default, newest, repeated_failures, kept) on an install with a
        release state or kept backups.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    if platform is None:
        from installer.engine import context

        platform = context.this_platform()
    repo_root = Path(repo_root)

    st = deps["detect_state"](None)
    if not st.docker_present:
        docker = "not installed"
    elif st.docker_late:
        docker = "unknown"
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
        "schedule": in_time(lambda: schedule_label(deps), "unknown"),
    }
    if update_record.code_is_stuck(record):
        updates["code_stuck"], code_line = _code_stuck(deps, env)
    else:
        code_line = in_time(deps["unsure_line"], None)

    claude = _claude(deps, run, repo_root, env, home, platform)

    fix = []
    if docker in ("not installed", "not answering"):
        fix.append(_docker_fix(st))
    elif "down" in (qdrant, arango, embed):
        fix.append("Bring the stack up with: embeddington start")
    change, troubles = st.release_change, st.release_troubles()
    advice = lines(troubles)
    if change in UNFINISHED:  # its own command goes first: any other change is refused
        advice = [UNFINISHED[change]]
    fix += advice
    if stores_populated is False and not advice and change is None:
        fix.append("The graph looks empty. Run: embeddington-setup (choose Repair)")
    if change not in UNFINISHED and tier in ("stale", "very-stale"):
        fix.append(f"Updates are {days} days old. Run: embeddington update")
    if code_line:
        fix.append(code_line)
    if claude["mcp_python_ok"] is False:
        fix.append(
            "Claude points at a different or missing Python for the server. "
            "Run: embeddington update"
        )
    if claude["code"] == "not registered":
        fix.append(
            "To use the graph from Claude Code, run: embeddington-setup --repair, and say yes "
            "to Claude"
        )
    if claude["code_connected"] is False:
        fix.append(
            "Claude Code can't start embeddington's tools. To see why, run: embeddington check"
        )
    if claude["desktop"] == "not wired":
        fix.append(f"To use the graph from Claude Desktop too, run: {desktop.OFFER_COMMAND}")
    for _name, found in _on_windows(claude, env=env):
        if found.fix:
            fix.append(found.fix)
    releases = _releases(env, home)
    if releases is not None and releases["held"] is None:
        fix.append("The release state can't be read (EMB-92). Run: embeddington releases list")
    if (releases or {}).get("pending_adds") and change not in UNFINISHED:
        names = ", ".join(releases["pending_adds"])
        rerun = "embeddington update" if releases["held"] else "embeddington-setup"
        fix.append(
            f"An install stopped before it added {names}; the next run adds them (to cancel "
            f"one: embeddington releases drop <name>). Run: {rerun}"
        )
    if releases is not None:
        emptied = st.releases_emptied if stores_populated is not None else None
        releases["emptied"] = None if emptied is None else list(emptied)
        releases["incomplete"] = [t.release for t in troubles if t.kind != "emptied"]
        releases["unfinished"] = change if change in UNFINISHED else None
        releases["running"] = change == "running"
        releases["advice"] = advice
    told = {t.release for t in troubles}
    for failure in (releases or {}).get("repeated_failures", []):
        if failure["release"] in told or change is not None:
            continue  # said above, or not to be mended before the change is finished
        fix.append(
            f"{failure['release']} failed the same way {failure['repeats']} updates in a row. "
            "Run: embeddington update, and follow the card it shows"
        )

    is_open = deps["network_open"]() if st.docker_reachable else None
    env_path = repo_root / "consumer" / ".env"
    still_open = network_access.still_open(env_path, is_open=is_open)
    if still_open:
        fix.append(still_open)

    doc = {
        "schema": STATUS_SCHEMA,
        "install_path": str(repo_root),
        "version": in_time(lambda: update_record.clone_version(repo_root, run), "unknown"),
        "stack": {
            "docker": docker,
            "qdrant": qdrant,
            "arango": arango,
            "embed": embed,
            "stores_populated": stores_populated,
            "network_open": is_open,
        },
        "updates": updates,
        "claude": claude,
        "fix": fix,
        "notices": _notices(env_path, env, home, is_open),
        "run": _run(env, home),
    }
    if releases is not None:
        doc["releases"] = releases
    return doc


def _mark(value):
    if value in ("running", "registered") or value.startswith("connected"):
        return "[green]✓[/green]"
    if value in ("down", "not answering", "not installed", "not registered", "not wired"):
        return "[red]✗[/red]"
    return "[yellow]?[/yellow]"


def _render_releases(console, releases):
    """The releases lines of `render_status` (nothing for a single-release install)."""
    if releases is None:
        return
    if releases["held"] is None:
        console.print("  Releases: [red]✗[/red] the release state can't be read")
    elif releases["held"]:
        default = releases["default"]
        searches = "the current release" if default == "current" else default
        newest = f" · newest {releases['newest']}" if releases["newest"] else ""
        console.print(
            f"  Releases: {escape(', '.join(releases['held']))} · searches use "
            f"{escape(str(searches))}{escape(newest)}"
        )
    elif releases["install"] == "releases":
        console.print("  Releases: [red]✗[/red] no release is held")
    else:
        console.print("  Releases: this install follows the single-release feed")
    if releases.get("pending_adds"):
        names = escape(", ".join(releases["pending_adds"]))
        console.print(f"  Still to add: {names} (an install stopped part way; the next run adds)")
    for item in releases["kept"]:
        console.print(f"  Kept:     {escape(item['path'])} ({item['kind']}, {item['size']})")


def _render_run(console, run):
    """A line for a background run that is going, or didn't go well; else nothing.

    One that didn't go well is no longer news once a later run went well.
    """
    if run is None:
        return
    flow = run["flow"] or "run"
    if run["state"] == "running":
        article = "a" if flow == "run" else "an"
        at = ""
        if run["number"]:
            at = f", step {run['number']} of {run['of']} ({run['step']})"
        console.print(f"  Run:      {article} {escape(flow)} is running in the background{at}")
        return
    result = run["result"] or {}
    if run["state"] == "stopped":
        how = "stopped before it finished"
    elif result.get("error") or result.get("ok") is False:
        how = "failed"
    else:
        return
    if _superseded(run):
        return
    console.print(
        f"  Run:      [red]✗[/red] the last background {escape(flow)} {how}; "
        f"see {escape(run['log'])}"
    )
    if run["state"] == "stopped" and run.get("go_on_with"):
        console.print(f"            To go on, run: {escape(run['go_on_with'])}", soft_wrap=True)


def _render_claude_code(console, claude):
    """The Claude Code line of `render_status`, and where to look for it once registered."""
    code = claude["code"]
    if code != "registered":
        console.print(f"  Claude Code: {_mark(code)} {code}")
        return
    said = {True: ", connected", False: ", but it can't connect"}.get(claude["code_connected"], "")
    mark = _mark("down" if claude["code_connected"] is False else code)
    console.print(f"  Claude Code: {mark} registered in {escape(claude['code_settings'])}{said}")
    console.print(f"               [dim]{claude_step.WHERE_TO_LOOK}[/dim]")


_WINDOWS_MARKS = {
    "ok": "[green]✓[/green]",
    "bad": "[red]✗[/red]",
    "choice": "[dim]–[/dim]",
    "unsure": "[yellow]?[/yellow]",
}


def _on_windows(claude, now=None, env=None):
    """Each Claude that is there on Windows: ``(name, windows_claude.Described)``."""
    windows = claude.get("windows")
    if windows is None:
        return
    for name, part in ((windows_claude.CODE, "code"), (windows_claude.DESKTOP, "desktop")):
        found = windows_claude.described(
            windows, part, lambda stamp: relative_time(stamp, now), env=env
        )
        if found is not None:
            yield name, found


def _render_windows(console, claude, now):
    """Claude on Windows: a line for each that is there, and the folders nobody looked into."""
    for name, found in _on_windows(claude, now):
        mark = _WINDOWS_MARKS[found.mark]
        console.print(f"  {name}: {mark} {escape(found.text)}", highlight=False, soft_wrap=True)
        for line in found.unseen:
            console.print(f"    {line}", markup=False, highlight=False, soft_wrap=True)


def render_status(console, status, now=None):
    """Print a status dict for a person. Times read as "25 min ago"; `--json` keeps the ISO.

    Args:
        console: rich Console.
        status: the dict `collect_status` returned.
        now: datetime override for the relative times (injected in tests).

    It reads the disk in one case: a background run that didn't go well gets no line once a
    later run went well, which the history (and, for a stopped run, the progress file) says.
    Both are found in the folder of the document's ``run.log`` path.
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
    releases = status.get("releases") or {}
    missing = []
    if stack["stores_populated"] and releases.get("emptied"):
        missing.append(f"the data of {escape(', '.join(releases['emptied']))} is gone")
    if releases.get("incomplete"):
        names = releases["incomplete"]
        missing.append(
            f"{escape(', '.join(names))} {'is' if len(names) == 1 else 'are'} incomplete"
        )
    if missing:
        graph += f", but {' and '.join(missing)}"
    elif releases.get("running"):
        graph += f" ({RUNNING})"
    elif releases.get("unfinished"):
        graph += (
            f" ({'an undo' if releases['unfinished'] == 'undo' else 'a migrate'} didn't finish)"
        )
    elif stack["stores_populated"] and releases.get("emptied", ()) is None:
        graph += " (not every release could be checked)"
    console.print(f"  Graph:    {graph}")
    if stack["network_open"] is not None:
        console.print(f"  Network:  {network_access.who_can_connect(stack['network_open'])}")
    if updates["last"]:
        age = relative_time(updates["last"], now)
        if age is None:
            age = f"{updates['days']}d ago" if updates["days"] is not None else "at an unknown time"
        console.print(f"  Updates:  last ran {age} ({updates['tier']})")
    else:
        console.print("  Updates:  no successful run recorded yet")
    console.print(f"  Schedule: {updates['schedule'] or 'not scheduled'}")
    _render_claude_code(console, claude)
    if claude["desktop"] != "unsupported":  # no Claude Desktop on this platform: say nothing
        desktop_state = claude["desktop"]
        if desktop_state.startswith("connected "):
            when = relative_time(desktop_state.removeprefix("connected "), now)
            desktop_state = f"connected {when}" if when else "connected"
            if claude.get("desktop_server") == desktop.UNKNOWN_SERVER:
                desktop_state += desktop.UNSURE_WHICH
        mark = _mark(claude["desktop"])
        if desktop_state in ("not installed", "not wired"):  # a choice, as `check` says too
            mark, desktop_state = "[dim]–[/dim]", f"{desktop_state} (optional)"
        console.print(f"  Claude Desktop: {mark} {desktop_state}")
    _render_windows(console, claude, now)
    if claude["last_connected"]:
        when = relative_time(claude["last_connected"], now) or claude["last_connected"]
        console.print(f"  Last client connection: {when}")
    _render_releases(console, status.get("releases"))
    _render_run(console, status.get("run"))
    for card in status.get("unavailable", {}).values():
        console.print(f"  [yellow]→ {escape(card['summary'])} {escape(card['fix'])}[/yellow]")
    for line in status["fix"]:
        console.print(f"  [yellow]→ {escape(line)}[/yellow]", soft_wrap=True)
    for item in status["notices"]:
        console.print(f"  [cyan]• {item['text']}[/cyan]")
