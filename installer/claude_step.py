"""Optional Claude wiring: install the server's deps, verify it starts, offer reach.

Never fatal — the graph is complete and usable without Claude. Failures show EMB-51 as
a warning and the flow continues.

Note what this module does NOT do: write a password anywhere. server.py falls back to the
consumer stack's own .env, which already holds that credential at 0600 from install time,
so nothing here needs to copy it into a second file. One secret, one place on disk. The
configuration the server reads is therefore complete the moment the stack exists —
independent of the shell, the working directory, or whether the client is a GUI.
"""

import json
import os
import pwd
import shlex
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from installer import (
    desktop,
    errors,
    mcp_clients,
    mcp_env,
    runner,
    ui,
    windows_claude,
    windows_side,
)
from installer.windows_side import is_windows_program


def linux_claude(which=shutil.which, *, platform=None) -> str | None:
    """Where Claude Code is on this system. In WSL2, the one of Windows doesn't count.

    WSL2 puts Windows' Path behind its own, so Linux finds a Claude Code from npm there. What it
    registers is for Windows, where this system's paths mean nothing; `windows_claude` does that.

    Args:
        which: `shutil.which`-compatible callable.
        platform: As `context.this_platform` names it (default: what it says). Only WSL2 has
            Windows under ``/mnt/<letter>/``: another PC can have a second disk there.

    Returns:
        Its path, or None.
    """
    found = which("claude")
    return None if found is None or _is_of_windows(found, platform) else found


def _is_of_windows(path, platform=None):
    """Whether a program is one of Windows, seen from WSL2."""
    return is_windows_program(path) and _platform(platform) == "wsl2"


def _platform(given):
    """The platform to go by: in WSL2 `sys.platform` says "linux", which hides the Windows there."""
    from installer.engine import context

    return context.this_platform() if given is None else given


def _listed(names):
    """One name, or "A and B", or "A, B and C"."""
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


def offer_claude_wiring(
    console,
    run,
    repo_root,
    *,
    assume_yes,
    which=None,
    input_fn=input,
    platform=None,
    home=None,
    read_clients=None,
    sleep=None,
    now=None,
    http_post=None,
    windows=True,
    handshake=False,
):
    """Install the server's deps once, prove it starts, then offer each Claude found.

    Claude Code (the `claude` CLI on PATH) gets the every-directory registration offer;
    Claude Desktop (macOS) gets its own offer, made only after a real MCP handshake
    passes, because Desktop launches the server with nobody watching a terminal. In WSL2 the
    same goes for each Claude on Windows (`windows_claude.offer`). Nothing here writes a
    password: server.py reads consumer/.env itself.

    Never fatal. Every failure here is shown and stepped over; the graph is complete and
    queryable without any of it.

    Args:
        console: rich Console for output.
        run: Callable that runs a subprocess command (takes cmd argv list).
        repo_root: Path to the repo root.
        assume_yes: If True, skip prompts and assume affirmative answers. Unattended
            runs never register Claude Code, touch Claude Desktop or change anything in Windows.
        which: Callable to locate a binary on PATH (default: shutil.which).
        input_fn: Callable to read user input (default: builtins.input).
        platform: As `context.this_platform` names it (default: what it says).
        home: home directory (default: Path.home()).
        read_clients: zero-argument callable returning the MCP client record (default:
            mcp_clients.read_clients).
        sleep: pause function for the Desktop connection wait (default: time.sleep).
        now: zero-argument callable returning an aware datetime (default: UTC now).
        http_post: runner.http_post-compatible callable that asks the search model
            (default: that one).
        windows: False leaves Claude on Windows out, for a caller that connects it itself.
        handshake: Whether the server must also pass `smoke_test_server` before anything is said
            to work or registered. It always must before an offer about Windows.

    Returns:
        WiringResult describing each part of the outcome.
    """
    which = shutil.which if which is None else which
    platform = _platform(platform)
    home = Path.home() if home is None else Path(home)
    has_code = linux_claude(which, platform=platform) is not None
    has_desktop = desktop.detect_desktop(platform=platform, home=home).installed
    both, on_windows, outdated, unconnected, unseen = None, [], [], [], ""
    if platform == "wsl2" and windows:
        console.print("[dim]Looking for Claude on Windows.[/dim]")
        seen = windows_side.look(run, platform=platform)
        both = windows_claude.find(run, seen, repo_root, home=home)
        on_windows = [one.name for one in both if one.there]
        outdated = [one.name for one in both if one.outdated]
        unconnected = [
            one.name for one in both if one.there and not one.entry.right and not one.outdated
        ]
        unseen = "" if seen.facts else both[0].entry.says

    def held(why):
        return None if both is None else windows_claude.held(both, why)

    def inside_wsl2():
        if both is None or not has_code:
            return ""
        return _registered_for(run, repo_root)

    if not (has_code or has_desktop or on_windows) and both and both[1].there is None:
        folders = [f"{says}." for says in both[1].unseen]
        for line in folders or [windows_claude.silence_line(unseen)]:
            console.print(line, style="dim", markup=False, soft_wrap=True)
        return WiringResult("no-claude", "not-run", "not-offered", windows=held(""))
    if not (has_code or has_desktop or on_windows):
        console.print(
            "[dim]Neither Claude Code nor Claude Desktop is installed here, so there is "
            "nothing to wire up. The graph works either way; mcp/README.md shows how to "
            "connect Claude later.[/dim]"
        )
        return WiringResult("no-claude", "not-run", "not-offered")
    if assume_yes and unseen:
        line = windows_claude.silence_line(unseen)
        console.print(line, style="dim", markup=False, soft_wrap=True)
    it = "them" if len(outdated) > 1 else "it"
    for names, words in (
        (outdated, f"out of date. To repair {it} after your yes"),
        (unconnected, "connected only with your yes. To connect later"),
    ):
        if assume_yes and names:
            line = f"{_listed(names)}: {words}, {windows_claude.later()}"
            console.print(line, style="dim", markup=False, soft_wrap=True)
    if assume_yes and not has_code:
        if on_windows:
            on = held(windows_claude.UNATTENDED)
            return WiringResult("skipped", "not-run", "not-offered", windows=on)
        # Claude Desktop is wired only with someone at the keyboard, so an unattended run
        # has nothing to install the server's dependencies for.
        console.print(
            "[dim]Claude Desktop is set up only in an interactive run: run "
            "embeddington-setup again to add embeddington to it.[/dim]"
        )
        return WiringResult("skipped", "not-run", "not-offered")

    linux = (("Claude Code", has_code), ("Claude Desktop", has_desktop))
    found = _listed([name for name, present in linux if present] + on_windows)
    if not ui.confirm(
        console,
        f"{found} detected. Wire up the embeddington MCP server (installs mcp/ deps)?",
        default=True,
        assume_yes=assume_yes,
        input_fn=input_fn,
    ):
        on = held(windows_claude.CHOSEN)
        return WiringResult("skipped", "not-run", "not-offered", windows=on)

    if mcp_env.ensure_mcp_env(run, repo_root) == "failed":
        error = errors.SetupError(
            "EMB-51",
            "Installing the MCP server's dependencies failed (the graph itself is fine).",
            _install_by_hand(repo_root),
        )
        ui.show_error(console, error)
        on, inside = held(windows_claude.PACKAGES), inside_wsl2()
        return WiringResult(
            "failed", "not-run", "not-offered", error=error, windows=on, inside=inside
        )

    wake_search_model(console, runner.http_post if http_post is None else http_post)
    verify_status, detail = verify_mcp_server(run, repo_root)
    # A Windows that is silent now may answer by the time it is asked again.
    handshake = handshake or (not assume_yes and bool(on_windows or unseen))
    if verify_status == "verified" and handshake:
        status, detail = smoke_test_server(run, repo_root)
        verify_status = "verified" if status == "ok" else status
    if verify_status != "verified":
        # Shown, never raised: a server that won't start costs the user nothing they
        # already had, and the data update that preceded this is worth keeping.
        ui.show_error(console, mcp_verification_error(verify_status, detail, repo_root=repo_root))
        on, inside = held(windows_claude.SERVER), inside_wsl2()
        return WiringResult("installed", verify_status, "not-offered", windows=on, inside=inside)

    console.print("\n[green]✓[/green] MCP server verified — it starts and answers.")
    registration = "no-cli"
    if has_code:
        registration = offer_user_scope(
            console, run, repo_root, assume_yes=assume_yes, input_fn=input_fn
        )
        if registration in ("registered", "refreshed", "current"):
            console.print(
                f"  Registered as [bold]{USER_SCOPE_NAME}[/bold]: run [bold]claude[/bold] from "
                "anywhere and type [bold]/mcp[/bold] to see it."
            )
        else:
            if registration == "failed":
                console.print(
                    "  [yellow]Claude Code didn't accept the registration[/yellow], so the "
                    "graph isn't available in every directory yet. To add it yourself, run:"
                )
                command = shlex.join(_mcp_add_argv(repo_root))
                console.print(f"  {command}", markup=False, highlight=False, soft_wrap=True)
            console.print(
                "  To query the graph: [bold]cd <your clone> && claude[/bold], then approve "
                "the 'embeddington' server. No venv activation and no exported password — "
                "the server reads consumer/.env itself."
            )

    desktop_result = None
    if has_desktop:
        desktop_result = _offer_desktop(
            console,
            run,
            repo_root,
            assume_yes=assume_yes,
            input_fn=input_fn,
            home=home,
            platform=platform,
            read_clients=mcp_clients.read_clients if read_clients is None else read_clients,
            sleep=time.sleep if sleep is None else sleep,
            now=(lambda: datetime.now(timezone.utc)) if now is None else now,
        )
    on = held(windows_claude.UNATTENDED)
    if both and handshake and not assume_yes:
        # It looks at Windows again: the packages and the checks can have taken minutes.
        at = datetime.now(timezone.utc) if now is None else now()
        how = {"platform": platform, "input_fn": input_fn, "now": at, "home": home}
        on = windows_claude.offer(console, run, repo_root, **how)
    return WiringResult(
        "installed", verify_status, registration, desktop_result, windows=on, handshake=handshake
    )


def _by_hand(repo_root, *parts):
    """A path in the clone as a command names it: absolute and quoted, so it runs anywhere."""
    return shlex.quote(str(Path(repo_root).absolute().joinpath(*parts)))


def _install_by_hand(repo_root):
    """EMB-51's fix: the server's package install, to run in a terminal and read."""
    python = _by_hand(repo_root, mcp_env.MCP_ENV_DIR, "bin", "python")
    env = _by_hand(repo_root, mcp_env.MCP_ENV_DIR)
    return (
        f"To see why, run `{python} -m pip install -r "
        f"{_by_hand(repo_root, 'mcp', 'requirements.txt')}`. If {env} doesn't exist yet, first "
        f"run `{_by_hand(repo_root, mcp_env.LEGACY_ENV_DIR, 'bin', 'python')} -m venv {env}`."
    )


def _offer_desktop(console, run, repo_root, *, assume_yes, **wiring):
    """Gate the Desktop offer on a real handshake, run once, then make the offer.

    Desktop starts the server on its own, so a failure there surfaces only as a closed
    connection inside the app. The handshake check (in limited mode, so it passes while
    the stores are still coming up) is what makes the offer safe to make. Unattended runs
    skip both: they never touch Desktop.

    Returns:
        desktop.DesktopResult.
    """
    if not assume_yes:
        error = mcp_verification_error(*smoke_test_server(run, repo_root), repo_root=repo_root)
        if error is not None:
            ui.show_error(console, error)
            return desktop.DesktopResult("skipped", False)
    return desktop.offer_desktop_wiring(console, run, repo_root, assume_yes=assume_yes, **wiring)


def offer_desktop_only(
    console,
    run,
    repo_root,
    *,
    input_fn=input,
    platform=None,
    home=None,
    read_clients=None,
    sleep=None,
    now=None,
):
    """`embeddington-setup --desktop`: just the Claude Desktop offer, for an install.

    For someone who said no when an update offered it, or who installed Claude Desktop
    after embeddington. Sets the server's own environment up first when it is missing
    (asking to add Desktop is consent to what Desktop needs), then the same handshake
    check and offer the installer makes. Interactive only: the caller never runs it
    unattended.

    Args:
        console: rich Console for output.
        run: runner.run-compatible callable.
        repo_root: the clone root.
        input_fn: prompt reader.
        platform: As `context.this_platform` names it (default: what it says).
        home: home directory (default: Path.home()).
        read_clients: zero-argument callable returning the MCP client record (default:
            mcp_clients.read_clients).
        sleep: pause function for the connection wait (default: time.sleep).
        now: zero-argument callable returning an aware datetime (default: UTC now).

    Returns:
        desktop.DesktopResult; route "failed" when the server's environment couldn't be
        set up or the server failed its handshake (the error is shown).
    """
    platform = _platform(platform)
    home = Path.home() if home is None else Path(home)
    repo_root = Path(repo_root)
    if platform not in ("darwin", "wsl2"):
        console.print(
            "Claude Desktop setup is for macOS and Windows; there is nothing to add here."
        )
        return desktop.DesktopResult("unsupported", False)
    if platform == "wsl2":
        missing = _no_desktop_in_windows(console, run, repo_root, platform, home)
        if missing is not None:
            return missing
    elif not desktop.detect_desktop(platform=platform, home=home).installed:
        console.print(
            "Claude Desktop isn't installed here. Install it, open it once, then run "
            f"{desktop.OFFER_COMMAND} again."
        )
        return desktop.DesktopResult("not-installed", False)

    if not mcp_env.mcp_deps_installed(run, repo_root):
        if mcp_env.ensure_mcp_env(run, repo_root) == "failed":
            ui.show_error(
                console,
                errors.SetupError(
                    "EMB-51",
                    "Installing the MCP server's dependencies failed (the graph itself is fine).",
                    _install_by_hand(repo_root),
                ),
            )
            return desktop.DesktopResult("failed", False)

    error = mcp_verification_error(*smoke_test_server(run, repo_root), repo_root=repo_root)
    if error is not None:
        ui.show_error(console, error)
        return desktop.DesktopResult("failed", False)
    flow = {
        "input_fn": input_fn,
        "home": home,
        "platform": platform,
        "read_clients": mcp_clients.read_clients if read_clients is None else read_clients,
        "sleep": time.sleep if sleep is None else sleep,
        "now": (lambda: datetime.now(timezone.utc)) if now is None else now,
    }
    if platform == "wsl2":
        return _desktop_in_windows(console, run, repo_root, **flow)
    return desktop.offer_desktop_wiring(console, run, repo_root, assume_yes=False, **flow)


def _no_desktop_in_windows(console, run, repo_root, platform, home):
    """Say why Claude Desktop on Windows can't be offered: a DesktopResult, or None when it can."""
    console.print("[dim]Looking for Claude Desktop on Windows.[/dim]")
    seen = windows_side.look(run, platform=platform)
    _code, found = windows_claude.find(run, seen, repo_root, home=home)
    if found.there:
        return None
    if found.there is None:
        console.print(
            f"I couldn't look for Claude Desktop on Windows: {found.entry.says}. If it is "
            f"installed there, later {windows_claude.later('--desktop')}",
            markup=False,
            soft_wrap=True,
        )
        return desktop.DesktopResult("failed", False)
    console.print(
        "Claude Desktop isn't installed on Windows. Install it there, open it once, then "
        f"{windows_claude.later('--desktop')}",
        markup=False,
        soft_wrap=True,
    )
    return desktop.DesktopResult("not-installed", False)


def _desktop_in_windows(
    console, run, repo_root, *, input_fn, home, platform, read_clients, sleep, now
):
    """`offer_desktop_only` for WSL2: the offer, then the wait for the first connection."""
    since = now()
    how = {"platform": platform, "input_fn": input_fn, "now": since, "home": home}
    done = windows_claude.offer_desktop(console, run, repo_root, **how)
    if done == "current":
        server = desktop.desktop_server(read_clients, repo_root)
        here = server == desktop.THIS_INSTALL
        return desktop.DesktopResult("config", here, (), server == desktop.UNKNOWN_SERVER)
    if done != "config":
        return desktop.DesktopResult("failed" if done == "failed" else "skipped", False)
    return desktop.wait_after_config(
        console, read_clients, repo_root, since=since, sleep=sleep, input_fn=input_fn
    )


def ensure_claude_wiring(console, run, repo_root, *, http_post=None):
    """Prompt-free wiring refresh for the update path. Never raises, never asks.

    Mirrors the cron step's split: refresh what the user already has, never introduce
    something that needs consent. That is what makes it safe to run from an unattended
    nightly update — and what lets an install broken by the old configuration repair
    itself without anybody doing anything.

    The server is only probed when its dependencies are actually installed. A user who
    declined Claude wiring should not be nagged about a component they never wanted.

    Nothing here writes configuration: an install left broken by an older installer is
    repaired by the code update alone (.mcp.json's interpreter and server.py's password
    fallback both arrive with the pull), so this step only has to re-verify and repoint.

    Args:
        console: rich Console for output.
        run: runner.run-compatible callable.
        repo_root: the clone root.
        http_post: runner.http_post-compatible callable that asks the search model
            (default: that one).

    Returns:
        WiringResult (deps here reports what was found, not what was installed). When
        moving the server failed, its ``error`` isn't shown yet: the caller does that.
    """
    if not mcp_env.mcp_deps_installed(run, repo_root):
        # An install from before .mcp-venv has the deps in .venv. That user already opted
        # in, so migrating them is not new consent; someone with neither never did.
        if not mcp_env.legacy_mcp_deps(run, repo_root):
            return WiringResult("absent", "not-run", "not-offered")
        if mcp_env.ensure_mcp_env(run, repo_root) == "failed":
            error = errors.SetupError(
                "EMB-51",
                "Moving the MCP server to its own environment failed (the graph itself is fine).",
                _install_by_hand(repo_root),
            )
            return WiringResult("failed", "not-run", "not-offered", error=error)

    wake_search_model(console, runner.http_post if http_post is None else http_post)
    verify_status, detail = verify_mcp_server(run, repo_root)
    if verify_status not in ("verified", "stack"):
        # "stack" is the containers being down mid-update, not a wiring problem, and it
        # resolves itself; anything else is worth a word. And the registration is left
        # exactly as it is: repointing it at a server that just failed to start would
        # trade whatever the user has for something known to be broken.
        ui.show_error(console, mcp_verification_error(verify_status, detail, repo_root=repo_root))
        return WiringResult("present", verify_status, "not-offered")

    return WiringResult("present", verify_status, refresh_user_scope(run, repo_root))


EMBED_URL = "http://127.0.0.1:8100/embed"
# Seconds for the search model's first answer. After an install GitHub's Intel Mac took 39 once,
# and between two and three minutes another time.
WAKE_PATIENCE = 300


def wake_search_model(console, http_post):
    """Get one real answer out of the search model before the server asks it for one.

    The model answers slowly after its start, and after something else needed the memory it
    was in; an install does both. The server's own check allows it seconds, because a client
    waits for the server. Never raises: without an answer the server's check says what is wrong.

    Args:
        console: rich Console; it is told only when the model is slow.
        http_post: runner.http_post-compatible callable.
    """
    for patience in (5, WAKE_PATIENCE):
        try:
            http_post(EMBED_URL, {"texts": ["Are you awake?"]}, timeout=patience)
            return
        except TimeoutError:
            if patience != WAKE_PATIENCE:
                console.print(
                    "[dim]The search model is slow to answer, as it can be right after an "
                    f"install. I'll give it up to {WAKE_PATIENCE // 60} minutes.[/dim]"
                )
        except OSError:  # nothing listens there: waiting can't help
            return


# Generous: the server's startup sanity check makes real calls to the local stores, and a
# cold container answers slowly. This only bounds a hang, it is not a latency budget.
MCP_VERIFY_TIMEOUT = 60


def _stderr_tail(text, lines=3):
    """The last few non-blank lines — the part that names the actual failure."""
    kept = [line for line in (text or "").splitlines() if line.strip()]
    return "\n".join(kept[-lines:]).strip()


def _diagnose(res):
    """Classify a probe result into (status, detail).

    Every one of these reaches the user's client as the same "Connection closed", so the
    wizard's whole value here is telling them apart. Signatures are taken from the
    server's own startup paths, not guessed.

    Args:
        res: RunResult from the probe spawn.

    Returns:
        (status, detail) where status is verified | no-interpreter | deps | password |
        stack | unknown.
    """
    text = f"{res.err or ''}\n{res.out or ''}"
    if res.rc == 0:
        return "verified", ""
    if res.rc == 127 or "command not found" in text:
        return "no-interpreter", _stderr_tail(text)
    if "No module named" in text:
        return "deps", _stderr_tail(text)
    if "Missing required env var" in text:
        return "password", _stderr_tail(text)
    if "Refusing to start" in text:
        return "stack", _stderr_tail(text)
    return "unknown", _stderr_tail(text)


def verify_mcp_server(run, repo_root, *, timeout=MCP_VERIFY_TIMEOUT):
    """Actually start the server and see what happens. Never raises.

    Spawns exactly what the client will spawn — the server's own `.mcp-venv` interpreter, the
    repo-relative script, the same working directory — with stdin closed. Measured: a
    healthy server takes the EOF, shuts down cleanly, and exits 0. The probe runs
    WITHOUT limited mode (even if the caller's environment sets it), so a down stack
    fails loudly here instead of passing as "limited".

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root.
        timeout: seconds before the probe is treated as hung.

    Returns:
        (status, detail) — see _diagnose. "timeout" when the server never exited.
    """
    interpreter = mcp_env.mcp_python(repo_root)
    strict_env = {k: v for k, v in os.environ.items() if k != "EMBEDDINGTON_LIMITED_MODE"}
    try:
        res = run(
            [str(interpreter), "mcp/server.py"],
            cwd=repo_root,
            env=strict_env,
            timeout=timeout,
            stdin_devnull=True,
        )
    except subprocess.TimeoutExpired:
        return "timeout", f"still running after {timeout}s with stdin closed"
    return _diagnose(res)


EXPECTED_TOOLS = (
    "enrich",
    "vector_search",
    "kg_find_entities",
    "kg_get_entity",
    "kg_neighbors",
    "kg_path",
    "kg_schema",
    "embeddington_status",
)


def smoke_test_server(run, repo_root, *, timeout=MCP_VERIFY_TIMEOUT):
    """Do a real MCP handshake against the server and check its tool list. Never raises.

    Runs installer/mcp_smoke.py under the server's own `.mcp-venv` interpreter, in limited
    mode so it passes even while the stores are still coming up. Unlike verify_mcp_server
    (which only proves the process starts and exits on EOF), this proves a client can
    connect and see every tool.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root.
        timeout: seconds before the check is treated as hung.

    Returns:
        (status, detail): "ok" | "missing-tools" (detail names them) | "failed" (detail
        is the stderr tail) | "handshake-timeout" (no answer in time).
    """
    cmd = [
        str(mcp_env.mcp_python(repo_root)),
        str(repo_root / "installer" / "mcp_smoke.py"),
        str(repo_root / "mcp" / "server.py"),
    ]
    try:
        res = run(cmd, cwd=repo_root, env={**os.environ, **mcp_env.LIMITED_ENV}, timeout=timeout)
    except subprocess.TimeoutExpired:
        return "handshake-timeout", f"no answer after {timeout}s"
    if res.rc != 0:
        return "failed", _stderr_tail(res.err or res.out)
    try:
        listed = set(json.loads(res.out)["tools"])
    except (ValueError, KeyError, TypeError):
        return "failed", _stderr_tail(res.out or res.err) or "unreadable output"
    missing = [name for name in EXPECTED_TOOLS if name not in listed]
    if missing:
        return "missing-tools", ", ".join(missing)
    return "ok", ""


# {python}, {server}, {smoke} and {requirements} are filled in with this clone's own paths.
_VERIFY_FIXES = {
    "no-interpreter": (
        "The server's .mcp-venv is missing or incomplete. Re-run embeddington-setup and "
        "accept the Claude step; it rebuilds the environment."
    ),
    "deps": (
        "Re-run embeddington-setup and accept the Claude step, or install them yourself "
        "with the server's own interpreter: {python} -m pip install "
        "-r {requirements}"
    ),
    "password": (
        "The server reads ARANGO_ROOT_PASSWORD from consumer/.env, so this usually means "
        "that file is missing or empty — re-run embeddington-setup to regenerate it. To "
        "point the server somewhere else instead, set ARANGO_PASSWORD in mcp/.env."
    ),
    "stack": (
        "This is the local stack being down, not the Claude wiring — that part is fine. "
        "Run embeddington-setup --check to see which container isn't answering."
    ),
    "timeout": (
        "The server started but never exited when its input closed. Run it by hand to "
        "watch it: {python} {server} < /dev/null"
    ),
    "handshake-timeout": (
        "The server didn't finish the MCP handshake in time; a stack that is still "
        "starting can be slow. Run the check yourself to watch it: "
        "{python} {smoke} {server}"
    ),
    "missing-tools": (
        "The server started but doesn't offer every tool, so the code and the install "
        "are out of step. Run embeddington-setup again to update, then reopen Claude."
    ),
    "failed": ("Run the check yourself to see the whole error: {python} {smoke} {server}"),
    "unknown": ("Run the probe yourself to see the whole error: {python} {server} < /dev/null"),
}


def mcp_verification_error(status, detail, *, repo_root):
    """Turn a non-verified probe status into a SetupError; None when it verified.

    Args:
        status: a status from verify_mcp_server or smoke_test_server.
        detail: the accompanying detail (the server's own words, when it had any).
        repo_root: the clone root, so that the commands in the fix run from any folder.

    Returns:
        errors.SetupError (EMB-52), or None when status is "verified" or "ok".
    """
    if status in ("verified", "ok"):
        return None
    said = f" It said: {detail}" if detail else ""
    what = {
        "missing-tools": "is missing tools",
        "handshake-timeout": "didn't answer the MCP handshake",
    }.get(status, "didn't start when I probed it")
    return errors.SetupError(
        "EMB-52",
        f"The MCP server {what} ({status}).{said}",
        _VERIFY_FIXES.get(status, _VERIFY_FIXES["unknown"]).format(
            python=_by_hand(repo_root, mcp_env.MCP_ENV_DIR, "bin", "python"),
            server=_by_hand(repo_root, "mcp", "server.py"),
            smoke=_by_hand(repo_root, "installer", "mcp_smoke.py"),
            requirements=_by_hand(repo_root, "mcp", "requirements.txt"),
        ),
    )


# Distinct from the project-scoped server in .mcp.json on purpose. Measured: the same
# name in two scopes makes the client print a standing "defined in multiple scopes with
# different endpoints" warning on every listing, and the project entry wins in-project
# anyway. Two names, no warning, and the scopes stay tellable apart.
USER_SCOPE_NAME = "embeddington-local"
# People look under /plugin, or in the session they already had open; it is in neither.
WHERE_TO_LOOK = f"in a new Claude Code session, type /mcp to see {USER_SCOPE_NAME}"


def _mcp_add_argv(repo_root):
    """The registration command. Absolute paths are mandatory, not tidy: measured, a
    relative command under user scope is never spawned at all from another directory.
    The env is `mcp_env.server_env()`: limited mode, plus the state dir when it isn't the
    default."""
    return [
        "claude",
        "mcp",
        "add",
        USER_SCOPE_NAME,
        "--scope",
        "user",
        *(arg for k, v in mcp_env.server_env().items() for arg in ("-e", f"{k}={v}")),
        "--",
        str(mcp_env.mcp_python(repo_root)),
        str(repo_root / "mcp" / "server.py"),
    ]


def _run_claude(run, argv):
    """Run a ``claude`` command with stdin closed; every one of them goes through here.

    install.sh starts the installer with ``< /dev/tty``, and Claude Code's macOS build
    exits 1 with "EINVAL: invalid argument, kqueue" when it inherits that. None of these
    commands asks anything, so none of them needs the person's keyboard.

    A ``claude`` of Windows isn't run: for `linux_claude` there is none then.
    """
    if _is_of_windows(shutil.which(argv[0]) or ""):
        return runner.RunResult(127, "", f"command not found: {argv[0]}")
    return run(argv, stdin_devnull=True)


class Registration(NamedTuple):
    """What Claude Code has on file for our user-scope registration."""

    command: str
    args: str  # "" when there are none
    # True or False when Claude Code tried the server, None when it didn't: it only does
    # that from a folder the person has trusted.
    connected: bool | None
    scope: str = ""  # "User config (available in all your projects)", as Claude Code words it
    env: dict = {}


def registration(run):
    """Read our user-scope registration back from Claude Code.

    Parses `claude mcp get`. Args is returned as ONE element: our registration passes a
    single arg, and Claude prints args joined by spaces, so splitting would break a clone
    path that contains a space.

    Args:
        run: runner.run-compatible callable.

    Returns:
        A Registration, or None when there is no registration, no `claude` binary, or no
        Command line.
    """
    res = _run_claude(run, ["claude", "mcp", "get", USER_SCOPE_NAME])
    return _parsed(res.out) if res.rc == 0 else None


def _parsed(text):
    """The Registration in what `claude mcp get` printed, or None without a Command line."""
    command = args = connected = None
    scope, env, in_env = "", {}, False
    for line in text.splitlines():
        if in_env and line.startswith("    ") and "=" in line:
            name, _, value = line.strip().partition("=")
            env[name] = value
            continue
        key, _, value = line.strip().partition(":")
        in_env = key == "Environment"
        if key == "Scope" and not scope:
            scope = value.strip()
        elif key == "Command" and command is None:
            command = value.strip()
        elif key == "Args" and args is None:
            args = value.strip()
        elif key == "Status" and connected is None:
            words = value.split(None, 1)[-1:]  # past its ✔, ✘ or -
            connected = {"Connected": True, "Failed to connect": False}.get(*words or [""])
    if not command:
        return None
    return Registration(command, args or "", connected, scope, env)


def _points_here(found, repo_root):
    """Whether a registration is the one `_mcp_add_argv` would make for this clone.

    A variable we never set is the person's own and may stay. One of ours must be as we would
    set it, and a state dir from an install that kept its data elsewhere must not be there.
    """
    ours = {"EMBEDDINGTON_HOME": None, **mcp_env.server_env()}
    return (
        found is not None
        and found.scope.startswith("User")
        and found.command == str(mcp_env.mcp_python(repo_root))
        and found.args == str(repo_root / "mcp" / "server.py")
        and all(found.env.get(name) == value for name, value in ours.items())
    )


def settings_file(env, home, *, account_home=None):
    """The settings file Claude Code keeps user-scope servers in, for a person to read.

    Args:
        env: the environment `claude` runs with (needs CLAUDE_CONFIG_DIR, if set).
        home: the home directory it runs with.
        account_home: the account's own home directory (injected in tests).

    Returns:
        ``~/.claude.json`` for the account's own settings, else the file's full path: an
        answer about another home directory must not look like one about yours. Where Claude
        Code's config folder has a ``.config.json``, that one: it is used instead.
    """
    if env.get("CLAUDE_CONFIG_DIR"):
        folder = Path(env["CLAUDE_CONFIG_DIR"])
        name = ".config.json" if (folder / ".config.json").is_file() else ".claude.json"
        return str(folder / name)
    if account_home is None:
        account_home = pwd.getpwuid(os.getuid()).pw_dir
    instead = Path(home) / ".claude" / ".config.json"
    name = ".claude/.config.json" if instead.is_file() else ".claude.json"
    if Path(home) == Path(account_home):
        return f"~/{name}"
    return str(Path(home) / name)


def user_scope_present(run):
    """True iff a user-scope registration under our name exists. Never raises."""
    return _run_claude(run, ["claude", "mcp", "get", USER_SCOPE_NAME]).rc == 0


def _registered_for(run, repo_root):
    """`WiringResult.inside` for the registration there is now. Changes nothing."""
    if not user_scope_present(run):
        return "held"
    return "current" if _points_here(registration(run), repo_root) else "other"


def register_user_scope(run, repo_root):
    """Point the user-scope registration at THIS clone; return whether it stuck.

    Remove-then-add, because `claude mcp add` refuses an existing name — and does so
    while exiting 0, so its return code proves nothing. Success is confirmed by reading
    the registration back, which is the only trustworthy signal available.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the registration should point at.

    Returns:
        True iff a registration exists afterwards.
    """
    _run_claude(run, ["claude", "mcp", "remove", USER_SCOPE_NAME, "-s", "user"])  # absent is fine
    _run_claude(run, _mcp_add_argv(repo_root))
    return user_scope_present(run)


def remove_user_scope(run):
    """Drop the user-scope registration (uninstall). Never raises."""
    _run_claude(run, ["claude", "mcp", "remove", USER_SCOPE_NAME, "-s", "user"])
    return not user_scope_present(run)


def offer_user_scope(console, run, repo_root, *, assume_yes, input_fn=input):
    """Offer to make the server reachable from every directory.

    An existing registration is put right silently rather than re-offered — the same
    never-re-nag contract the cron step follows. Unattended runs cannot consent, so they
    neither prompt nor register.

    Returns:
        "registered" | "current" | "refreshed" | "declined" | "skipped-unattended" | "failed".
    """
    if assume_yes:
        return "skipped-unattended"
    existing = refresh_user_scope(run, repo_root)
    if existing != "absent":
        return existing
    if not ui.confirm(
        console,
        "Make the graph queryable from every directory, not just this clone?",
        default=True,
        input_fn=input_fn,
    ):
        return "declined"
    return "registered" if register_user_scope(run, repo_root) else "failed"


def refresh_user_scope(run, repo_root):
    """Update path: repoint an existing registration that is wrong; never create one.

    Adding a registration is a consent-bearing act, and an unattended nightly update is
    the wrong place to perform one.

    Returns:
        "current" (it is right already, and wasn't touched) | "refreshed" | "absent" | "failed".
    """
    res = _run_claude(run, ["claude", "mcp", "get", USER_SCOPE_NAME])
    if res.rc != 0:
        return "absent"
    if _points_here(_parsed(res.out), repo_root):
        return "current"
    return "refreshed" if register_user_scope(run, repo_root) else "failed"


@dataclass(frozen=True)
class WiringResult:
    """What the Claude step actually accomplished, for the receipt to report honestly."""

    deps: str  # installed | skipped | failed | no-claude
    verify: str  # verified | deps | password | stack | ... | not-run
    # registered | current | refreshed | declined | skipped-unattended | failed |
    # not-offered | absent | no-cli (Claude Desktop only: there is no Claude Code to register
    # with)
    registration: str
    # The Claude Desktop part: a desktop.DesktopResult, or None when Desktop wasn't found
    # or the server never verified.
    desktop: "desktop.DesktopResult | None" = None
    # Why the server's packages couldn't be installed (EMB-51), when they couldn't.
    error: "errors.SetupError | None" = None
    # What came of each Claude on Windows; None outside WSL2, and where it was left out.
    windows: windows_claude.Offered | None = None
    # Whether "verified" includes the handshake of `smoke_test_server`.
    handshake: bool = False
    # Claude Code inside WSL2, where the packages or the server failed: "held", or when it
    # was registered before, "current" for this clone and "other" for anything else. Empty when
    # there is none, and where ``windows`` is None.
    inside: str = ""
