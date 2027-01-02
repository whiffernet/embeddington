"""Findings: what this machine looks like, each with the evidence behind it.

A `Finding` is one fact about the machine in plain words: a state word (never a colour),
a value, and a small dict of evidence strings. The evidence is what a person (or a debug
report) can check; it is kept small on purpose. From docker only the server version and
context names are kept, never the full `docker info` or `context inspect` output, which
can carry registry and proxy settings. Nothing here changes the machine.
"""

import platform as platform_module
from dataclasses import asdict, dataclass, field

from consumer import state_paths
from consumer.releases import state as release_state
from installer import (
    desktop,
    disk_room,
    docker_ladder,
    install_record,
    preflight,
    stack,
    windows_claude,
    windows_side,
)
from installer import state as install_state
from installer.claude_step import linux_claude
from installer.docker_case import runtime_name
from installer.docker_probe import find_runtimes, rank_runtimes
from installer.runner import RunResult, TimeoutExpired

OK, WARN, MISSING = "OK", "WARN", "MISSING"
NOT_RUNNING, NOT_SUPPORTED = "NOT RUNNING", "NOT SUPPORTED"
UNFINISHED = "started, not finished"


@dataclass(frozen=True)
class Finding:
    """One fact about this machine.

    Attributes:
        key: Stable name, such as ``os`` or ``runtime:orbstack``.
        label: Plain-words name for display.
        state: One of OK, WARN, MISSING, NOT RUNNING, NOT SUPPORTED. A word, not a colour.
        value: What was found, in a few words.
        ok: True when fine, False when it blocks or hurts, None when it is only a note.
        evidence: Plain-string facts behind the value.
    """

    key: str
    label: str
    state: str
    value: str
    ok: bool | None
    evidence: dict[str, str] = field(default_factory=dict)


def _no_docker(_cmd, **_kw):
    """A `run` that finds no docker, so the preflight reuse below never probes the daemon."""
    return RunResult(127, "", "")


def _disk_path(ctx):
    """The nearest existing directory at or above the state directory."""
    path = ctx.state_dir()
    while not path.is_dir() and path != path.parent:
        path = path.parent
    return path


_SYSTEMS = {"darwin": "macOS", "linux": "Linux", "wsl2": "Linux on Windows (WSL)"}


def _os_finding(ctx):
    machine = platform_module.machine() or "unknown"
    system = _SYSTEMS.get(ctx.platform, ctx.platform)
    return Finding(
        "os", "Operating system", OK, f"{system} {machine}", True,
        {"platform": ctx.platform, "machine": machine},
    )  # fmt: skip


# The stack wants about 6-8 GB of RAM (README); below this the finding warns.
MIN_RAM_GIB = stack.MIN_MEMORY_GIB


def _memory_finding(ctx):
    """The memory the containers have. On a Mac that is their virtual machine's, so both
    figures are shown when that is what makes it too little."""
    computer = stack.detect_total_ram_bytes(ctx.run)
    total = stack.runtime_memory_bytes(ctx.run) or computer
    if total is None:
        return Finding("memory", "Memory", WARN, "unknown", None, {})
    gib = total / 2**30
    evidence = {"bytes": str(total), "detected": f"{gib:.1f} GB"}
    value = f"{gib:.0f} GB"
    if not stack.low_memory(total):
        return Finding("memory", "Memory", OK, value, True, evidence)
    evidence["wanted"] = "embeddington wants about 6-8 GB"
    if computer is not None and not stack.low_memory(computer):
        value = f"{value} for containers ({computer / 2**30:.0f} GB computer)"
        evidence["fix"] = docker_ladder.MORE_MEMORY
    return Finding("memory", "Memory", WARN, value, None, evidence)


def _disk_finding(row):
    fine = row.ok and not row.warn
    ok = True if fine else (None if row.ok else False)  # a low disk only warns; too low stops it
    return Finding(
        "disk", "Disk space", OK if fine else WARN, row.detail, ok, {"detail": row.detail}
    )


def _each_runtime_once(runtimes):
    """The runtimes to show, best first, as ``[(runtime, the other commands reaching it)]``.

    `find_runtimes` returns one entry per docker command and context, so a runtime two
    commands can reach comes back twice. A docker that can't be named is shown only when it
    is the one in use, or when there is no named one to show instead.
    """
    shown = []
    for rt in rank_runtimes(runtimes):
        for twin, others in shown:
            # No context: it couldn't be read, so this may be any of that runtime's.
            same_context = twin.context == rt.context or None in (twin.context, rt.context)
            if twin.name == rt.name and (same_context or rt.name == "unknown"):
                if rt.binary != twin.binary and rt.binary not in others:
                    others.append(rt.binary)
                break
        else:
            shown.append((rt, []))
    named = any(rt.supported and rt.name != "unknown" for rt, _others in shown)
    return [
        (rt, others)
        for n, (rt, others) in enumerate(shown)
        if rt.name != "unknown" or not named or (n == 0 and rt.answering)
    ]


def _runtime_finding(rt, key, name, others, another_works):
    evidence = {"binary": rt.binary}
    if others:
        evidence["also_reached_by"] = ", ".join(others)
    if rt.context:
        evidence["context"] = rt.context
    if rt.answer_ms is not None:
        evidence["answered_in"] = f"{rt.answer_ms} ms"
    if rt.server_version:
        evidence["server"] = rt.server_version
    if rt.compose_version:
        evidence["compose"] = rt.compose_version
    label = "Container runtime"
    if rt.supported and rt.answering:
        return Finding(key, label, OK, f"{name}, running", True, evidence)
    state = NOT_RUNNING if rt.supported else NOT_SUPPORTED
    if rt.gone or (rt.case is not None and rt.case.install_first):
        state = MISSING  # only its command or its context is left
    if rt.refuses_user:
        state = WARN  # it runs, only not for this user
    ok = None if another_works else False  # one is enough: a spare that is off hurts nothing
    return Finding(key, label, state, f"{name}, {rt.detail}", ok, evidence)


def _runtime_findings(runtimes):
    if not runtimes:
        return [Finding("runtime", "Container runtime", MISSING, "none found", False, {})]
    works = any(rt.supported and rt.answering for rt in runtimes)
    out, seen = [], set()
    for rt, others in _each_runtime_once(runtimes):
        key, name = f"runtime:{rt.name}", runtime_name(rt.name)
        if key in seen:  # another context of the same runtime, such as a second Colima profile
            key, name = f"{key}:{rt.context}", f"{name} ({rt.context})"
        seen.add(key)
        out.append(_runtime_finding(rt, key, name, others, works))
    return out


def _existing_install_finding(ctx):
    """Whether an install is here. It counts once it has its settings and data: `embeddington
    update` refuses anything less (EMB-34), so an install that stopped partway, to wait for
    a person or on an error, goes on as an install."""
    places = {
        "install_path": install_record.pointer_path(ctx.env, ctx.home),
        "cursor": state_paths.default_cursor_path(ctx.env, ctx.home),
        "releases": release_state.state_path(state_paths.resolve_state_dir(ctx.env, ctx.home)),
        "consumer_env": ctx.repo_root / "consumer" / ".env",
    }
    evidence = {k: "present" if ctx.exists(p) else "absent" for k, p in places.items()}
    found = {k for k, v in evidence.items() if v == "present"}
    if "consumer_env" in found and found & {"cursor", "releases"}:
        return Finding("existing_install", "Existing install", OK, "found", True, evidence)
    value = UNFINISHED if found else "none yet"
    return Finding("existing_install", "Existing install", MISSING, value, None, evidence)


def _claude_code_finding(ctx):
    path = linux_claude(ctx.which, platform=ctx.platform)
    if path:
        return Finding("claude_code", "Claude Code", OK, "installed", True, {"path": str(path)})
    return Finding("claude_code", "Claude Code", MISSING, "not found", None, {})


def _claude_desktop_finding(ctx):
    info = desktop.detect_desktop(
        platform=ctx.platform,
        home=ctx.home,
        exists=ctx.exists,
    )
    if not info.supported:
        return Finding(
            "claude_desktop", "Claude Desktop", NOT_SUPPORTED, "only on macOS and Windows", None, {}
        )
    if info.installed:
        return Finding("claude_desktop", "Claude Desktop", OK, "installed", True, {})
    return Finding("claude_desktop", "Claude Desktop", MISSING, "not found", None, {})


def look_at_windows(ctx):
    """Claude Code and Claude Desktop on Windows, for the findings and for the plan's questions.

    Args:
        ctx: The EngineContext.

    Returns:
        ``{key: windows_claude.Found}`` by the findings' keys; empty outside WSL2.
    """
    if ctx.platform != "wsl2":
        return {}
    seen = windows_side.look(ctx.run, platform=ctx.platform, env=ctx.env, sleep=ctx.sleep)
    code, desk = windows_claude.find(ctx.run, seen, ctx.repo_root, env=ctx.env, home=ctx.home)
    return {"windows_claude_code": code, "windows_claude_desktop": desk}


def _windows_finding(key, found):
    """One Claude on Windows. What couldn't be looked at is a WARN, never "not found"."""
    if found.there is False:
        return Finding(key, found.name, MISSING, "not found", None, {})
    if found.entry.whose == windows_claude.UNREADABLE:
        return Finding(key, found.name, WARN, found.entry.says, None, {})
    value = "installed, and connected to embeddington" if found.entry.right else "installed"
    evidence = {"path": found.path} if found.path else {}
    if found.entry.says and not found.entry.right:
        evidence["entry"] = found.entry.says
    return Finding(key, found.name, OK, "; ".join([value, *found.unseen]), True, evidence)


def _ports_finding(rows):
    evidence = {row.name.removeprefix("port "): row.detail for row in rows}
    taken = [row.name.removeprefix("port ") for row in rows if not row.ok]
    if taken:
        return Finding("ports", "Ports", WARN, f"taken: {', '.join(taken)}", False, evidence)
    unsure = [row.name.removeprefix("port ") for row in rows if row.warn]
    if unsure:
        value = f"couldn't check whose: {', '.join(unsure)}"
        return Finding("ports", "Ports", WARN, value, None, evidence)
    return Finding("ports", "Ports", OK, "free or already ours", True, evidence)


def _git_finding(ctx):
    path = ctx.which("git")
    if not path:
        return Finding("git", "git", MISSING, "not found", False, {})
    evidence = {"path": str(path)}
    try:
        res = ctx.run([str(path), "--version"], timeout=5)
    except TimeoutExpired:
        return Finding("git", "git", WARN, "didn't answer in time", None, evidence)
    if res.rc == 0 and res.out.strip():
        evidence["version"] = res.out.strip()
    return Finding("git", "git", OK, "installed", True, evidence)


def _python_finding(row):
    if row.ok:
        return Finding("python", "Python", OK, row.detail, True, {"detail": row.detail})
    return Finding("python", "Python", NOT_SUPPORTED, row.detail, False, {"detail": row.detail})


def collect_findings(ctx, *, runtimes=None, connect=None, disk_usage=None, on_windows=None):
    """Gather every finding, in a fixed order.

    The order is os, memory, disk, one row per container runtime, existing_install,
    claude_code, claude_desktop, in WSL2 windows_claude_code and windows_claude_desktop, ports,
    git, python. Disk, ports and python come from the preflight rows rather than being checked
    again here.

    Args:
        ctx: The EngineContext.
        runtimes: Runtimes to report (default: sensed and ranked now).
        connect: Port-listening check passed to the preflight (injected in tests).
        disk_usage: ``shutil.disk_usage``-compatible callable (default: one that counts the
            Windows drive too in WSL2).
        on_windows: What `look_at_windows` returned (default: it looks now).

    Returns:
        The list of Finding.
    """
    if runtimes is None:
        runtimes = rank_runtimes(find_runtimes(ctx))
    if disk_usage is None:
        disk_usage = windows_side.disk_usage(ctx.run, platform=ctx.platform, env=ctx.env)
    if on_windows is None:
        on_windows = look_at_windows(ctx)
    rows = {
        row.name: row
        for row in preflight.run_preflight(
            _no_docker,
            ctx.http_get,
            disk_path=_disk_path(ctx),
            disk_usage=disk_usage,
            connect=connect,
            disk_limits=disk_room.limits(
                ctx.platform, holds_data=disk_room.holds_data(ctx.env, ctx.home)
            ),
            running=lambda: install_state.running_services(ctx.run, ctx.repo_root),
        )
    }
    port_rows = [row for name, row in rows.items() if name.startswith("port ")]
    return [
        _os_finding(ctx),
        _memory_finding(ctx),
        _disk_finding(rows["disk"]),
        *_runtime_findings(runtimes),
        _existing_install_finding(ctx),
        _claude_code_finding(ctx),
        _claude_desktop_finding(ctx),
        *(_windows_finding(key, found) for key, found in on_windows.items()),
        _ports_finding(port_rows),
        _git_finding(ctx),
        _python_finding(rows["python"]),
    ]


def findings_to_json(findings):
    """Return the findings as a JSON-ready list of dicts.

    Args:
        findings: A list of Finding.

    Returns:
        One dict per finding with key, label, state, value, ok and evidence.
    """
    return [asdict(f) for f in findings]
