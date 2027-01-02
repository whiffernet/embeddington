"""Claude Desktop wiring on macOS: a one-click extension, with the config file as fallback.

The preferred route hands Claude Desktop a small extension bundle (`.mcpb`) and opens it,
so Desktop's own install window does the work and the user clicks Install there. When that
can't happen (an organization that blocks extensions, a window that never connects), the
fallback adds one entry, `embeddington-local`, to Desktop's config file: the change is
shown first, a backup is written first, and nothing else in the file is edited.

What this module never does: put a secret anywhere (the server reads `consumer/.env`
itself), print or edit any other entry in Desktop's config (they may hold passwords), or
act without a person present (unattended runs return before touching anything).
"""

import difflib
import json
import os
import re
import shlex
import shutil
import stat
import tempfile
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from rich.markup import escape

from consumer import state_paths
from installer import errors, mcp_clients, mcp_env, ui, update_record

# --- What the macOS probe established ----------------------------------------------------
# Probed on an organization-managed Mac with a throwaway extension and a stub server:
#  - Config-file servers connect; an existing hand-added entry worked.
#  - The client name below is confirmed: every `initialize` in Desktop's own MCP logs
#    carried clientInfo.name "claude-ai".
#  - That Mac's organization blocks extension installs (Install is greyed out, "contact
#    your organization owner"), so the extension route itself could not be tried there.
#  - Desktop extracts every bundle file at mode 0600 and ignores the zip's permission bits
#    (https://github.com/modelcontextprotocol/mcpb/issues/294), so a script inside the
#    bundle can't be exec'd; the launcher variant runs it through /bin/sh instead.
# Still unverified, because no extension has been installed end to end on a Mac: either
# bundle shape (MCPB reads entry_point as relative to the bundle, so the direct one's
# absolute path outside it is unproven; the launcher is untried), whether Desktop needs a
# restart after an install, and any file Desktop writes when an extension is installed.
# Tests import these rather than repeating their values.
#
# "direct": the manifest's command is the clone's absolute .mcp-venv python. "launcher":
# the bundle carries server/launch.sh, which execs that same python on server.py.
BUNDLE_VARIANT = "launcher"
# The clientInfo.name Claude Desktop sends on initialize (confirmed).
DESKTOP_CLIENT_NAMES = ("claude-ai",)
# Whether Desktop must be restarted before a freshly installed extension starts (unverified).
NEEDS_RESTART = False
# A file (relative to home) Desktop writes when an extension is installed, or None when
# the only evidence of an install is the server's own client record (unverified).
INSTALL_SIGNAL = None
# ------------------------------------------------------------------------------------------

DESKTOP_KEY = "embeddington-local"
BUNDLE_NAME = f"{DESKTOP_KEY}.mcpb"
LAUNCHER_PATH = "server/launch.sh"
CONFIG_RELPATH = Path("Library/Application Support/Claude/claude_desktop_config.json")
APP_PATHS = (Path("/Applications/Claude.app"), Path("Applications/Claude.app"))

# How long to wait for Desktop's first connection after its install window opens, and how
# often to look. A person is reading a dialog and clicking, so minutes, not seconds.
WAIT_TIMEOUT = 300
WAIT_POLL = 2
# Between quitting Desktop and reopening it: `open -a` on an app that is still shutting
# down only brings the dying window forward.
RESTART_PAUSE = 2
ENTER_THREAD_NAME = "embeddington-desktop-enter"

# Whose server it is: `desktop_server`'s answers, and `ConfigEntry.whose`, which also knows
# another's. Then what a person reads after "connected" when it is unknown.
THIS_INSTALL = "this install"
ANOTHER_INSTALL = "another install"
UNKNOWN_SERVER = "unknown"
UNSURE_WHICH = ", but I can't tell to which embeddington"

# Where a clone's server is, from its root.
_SERVER_PATH = "/mcp/server.py"

_UNCHANGED = "(unchanged)"
_HIDDEN = "(hidden)"
# What the preview may print of our own entry, which someone may have edited by hand: only
# values the installer writes. Env keys that hold a path, never a secret:
_SHOWN_ENV = ("EMBEDDINGTON_HOME",)
# and absolute paths that end in one of these (a python of a clone's, or its server).
_SHOWN_PATHS = (
    f"/{mcp_env.MCP_ENV_DIR}/bin/python",
    f"/{mcp_env.LEGACY_ENV_DIR}/bin/python",
    _SERVER_PATH,
)


@dataclass(frozen=True)
class DesktopInfo:
    """Whether Claude Desktop can be wired here, whether it is installed, and its config."""

    supported: bool
    installed: bool
    config_path: Path


@dataclass(frozen=True)
class MergePlan:
    """A proposed edit to Desktop's config, computed before anything is written.

    `before` is the file as read ("" when absent) and `after` what would be written; they
    are equal when nothing needs to change or when `ok` is False. `foreign` names other
    entries that look like embeddington (never their values). `reason` says why `ok` is
    False. `replaces` is the other folder our entry is set to run until now, if it is one.
    """

    ok: bool
    before: str
    after: str
    adopted: bool
    foreign: list
    reason: str
    replaces: str | None = None


class ConfigEntry(NamedTuple):
    """Whose server Desktop's `embeddington-local` entry runs.

    `whose` is THIS_INSTALL, ANOTHER_INSTALL or UNKNOWN_SERVER; `folder` is the clone root the
    entry names, None when it names none.
    """

    whose: str
    folder: str | None


@dataclass(frozen=True)
class DesktopResult:
    """How Claude Desktop was wired, for the receipt.

    `route` is one of extension, config, manual, skipped, not-installed, unsupported or
    failed (`embeddington-setup --desktop` couldn't get the server ready to offer);
    `connected` is True only when Desktop was seen connecting to this install. `unsure` is
    True instead when it connected to a server the record doesn't name. `foreign` names the
    other embeddington entries in Desktop's config (names only), which may have been the one
    that answered when `unsure`.
    """

    route: str
    connected: bool
    foreign: tuple = ()
    unsure: bool = False


def detect_desktop(*, platform, home, exists=Path.exists):
    """Find Claude Desktop. macOS only in this release; elsewhere it is unsupported.

    Args:
        platform: `sys.platform`-style name ("darwin" on macOS).
        home: the user's home directory.
        exists: path-existence check (injected in tests).

    Returns:
        DesktopInfo. Installed means the app is in /Applications or ~/Applications, or
        Desktop's config dir exists (it has run at least once).
    """
    home = Path(home)
    config_path = home / CONFIG_RELPATH
    if platform != "darwin":
        return DesktopInfo(False, False, config_path)
    apps = [p if p.is_absolute() else home / p for p in APP_PATHS]
    installed = any(exists(p) for p in [*apps, config_path.parent])
    return DesktopInfo(True, installed, config_path)


def desktop_entry(repo_root, *, home=None):
    """The server entry Desktop gets: absolute paths, and no secret in it.

    Args:
        repo_root: the clone root.
        home: the user's home directory (default: Path.home()); decides whether the
            installer's state dir is the default one.

    Returns:
        {"command": <abs .mcp-venv python>, "args": [<abs mcp/server.py>], "env": ...}
        where env is `mcp_env.server_env`: the limited-mode flag, plus
        `EMBEDDINGTON_HOME` when the state dir isn't the default.
    """
    root = Path(repo_root).absolute()
    return {
        "command": str(mcp_env.mcp_python(root)),
        "args": [str(root / "mcp" / "server.py")],
        "env": mcp_env.server_env(home=home),
    }


def bundle_version(described):
    """Turn `git describe` output into the semver a bundle manifest needs.

    Args:
        described: e.g. "v0.14.10", "v0.14.10-3-gabc1234", a bare SHA, or "unknown".

    Returns:
        "0.14.10", "0.14.10+3.gabc1234", "0.0.0+<sha>", or "0.0.0".
    """
    text = (described or "").strip()
    release = re.fullmatch(r"v?(\d+\.\d+\.\d+)(?:-(.+))?", text)
    if release:
        base, extra = release.groups()
        if not extra:
            return base
        return f"{base}+{re.sub(r'[^0-9A-Za-z]+', '.', extra).strip('.')}"
    if re.fullmatch(r"[0-9a-f]{4,40}", text):
        return f"0.0.0+{text}"
    return "0.0.0"


def bundle_manifest(repo_root, version, *, home=None):
    """The extension's manifest.json, pointing at this clone.

    Args:
        repo_root: the clone root.
        version: the clone's version as `git describe` gives it (coerced to semver here).
        home: the user's home directory (default: Path.home()).

    Returns:
        The manifest dict. Its env is `desktop_entry`'s: the limited-mode flag, plus the
        state dir when it isn't the default.
    """
    entry = desktop_entry(repo_root, home=home)
    if BUNDLE_VARIANT == "launcher":
        entry_point, command, args = LAUNCHER_PATH, "/bin/sh", ["${__dirname}/" + LAUNCHER_PATH]
    else:
        entry_point, command, args = entry["command"], entry["command"], entry["args"]
    return {
        "manifest_version": "0.3",
        "name": DESKTOP_KEY,
        "display_name": "embeddington",
        "version": bundle_version(version),
        "description": "Search your local embeddington knowledge graph.",
        "author": {"name": "embeddington"},
        "server": {
            "type": "binary",
            "entry_point": entry_point,
            "mcp_config": {"command": command, "args": args, "env": entry["env"]},
        },
        "compatibility": {"platforms": ["darwin"]},
    }


def _launcher_script(repo_root, home=None):
    entry = desktop_entry(repo_root, home=home)
    argv = " ".join(shlex.quote(part) for part in [entry["command"], *entry["args"]])
    return f'#!/bin/sh\nexec {argv} "$@"\n'


def build_bundle(repo_root, out_dir, version, *, home=None):
    """Write the extension bundle (a zip with manifest.json at its root). Atomic.

    Args:
        repo_root: the clone root.
        out_dir: where to put it (`<state dir>/desktop`); created if missing.
        version: the clone's version, as `git describe` gives it.
        home: the user's home directory (default: Path.home()).

    Returns:
        The bundle's path, `<out_dir>/embeddington-local.mcpb`.

    Raises:
        OSError: the directory or file could not be written.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / BUNDLE_NAME
    manifest = json.dumps(bundle_manifest(repo_root, version, home=home), indent=2) + "\n"
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".bundle.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh, zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", manifest)
            if BUNDLE_VARIANT == "launcher":
                launcher = zipfile.ZipInfo(LAUNCHER_PATH)
                launcher.external_attr = (stat.S_IFREG | 0o755) << 16
                launcher.compress_type = zipfile.ZIP_DEFLATED
                zf.writestr(launcher, _launcher_script(repo_root, home))
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return target


def open_bundle(run, path):
    """Hand the bundle to macOS, which opens Claude Desktop's install window. Never raises.

    Args:
        run: runner.run-compatible callable.
        path: the .mcpb file.

    Returns:
        Whether `open` succeeded.
    """
    return run(["open", str(path)]).rc == 0


def restart_desktop(run, *, sleep=None):
    """Quit Claude Desktop and open it again, so it reloads its config. Never raises.

    Args:
        run: runner.run-compatible callable.
        sleep: pause function (default: time.sleep; injected in tests).

    Returns:
        Whether both the quit and the relaunch succeeded. A failed quit is not followed by
        a relaunch, which would only bring the still-running app forward.
    """
    sleep = time.sleep if sleep is None else sleep
    if run(["osascript", "-e", 'quit app "Claude"']).rc != 0:
        return False
    sleep(RESTART_PAUSE)
    return run(["open", "-a", "Claude"]).rc == 0


def _parse_at(raw):
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


def _desktop_seen(clients, repo_root):
    """The Desktop connections that may be this clone's: [(datetime, ours, raw ISO)].

    `ours` is False for one whose entry names no server. One that only other installs
    answered is left out. The newest is the largest; of two as new, ours is.
    """
    found = []
    for name in DESKTOP_CLIENT_NAMES:
        entry = clients.get(name)
        seen = mcp_clients.seen_by(entry, repo_root) if isinstance(entry, dict) else None
        at = None if seen is None else _parse_at(seen[0])
        if at is not None:
            found.append((at, seen[1], seen[0]))
    return found


def _wait(read_clients, repo_root, *, since, sleep, skip, timeout=WAIT_TIMEOUT, poll=WAIT_POLL):
    """Poll the client record; "connected", "unsure", "timeout" or "skipped".

    "unsure" is a new connection whose entry names no server. One that only another install
    answered doesn't end the wait. Time is counted in poll intervals rather than read from a
    clock, so an injected sleep makes the whole wait instant. The record is written to the
    second, so `since` is floored to match.
    """
    floor = since.replace(microsecond=0)
    waited = 0
    while True:
        new = [ours for at, ours, _raw in _desktop_seen(read_clients(), repo_root) if at >= floor]
        if new:
            return "connected" if any(new) else "unsure"
        if waited >= timeout:
            return "timeout"
        if skip is not None and skip.is_set():
            return "skipped"
        sleep(poll)
        waited += poll


def wait_for_connection(
    read_clients, repo_root, *, since, sleep, timeout=WAIT_TIMEOUT, poll=WAIT_POLL, skip=None
):
    """Wait until Claude Desktop connects to this clone's server, or give up.

    Only clients named in DESKTOP_CLIENT_NAMES count, and only connections at or after
    `since`: Claude Code, the installer's own check and old entries are ignored.

    Args:
        read_clients: zero-argument callable returning mcp_clients.read_clients()'s dict.
        repo_root: the clone root.
        since: aware datetime; earlier connections don't count.
        sleep: pause function (injected in tests).
        timeout: seconds to wait in total.
        poll: seconds between looks.
        skip: optional threading.Event; once set, the wait ends at the next look.

    Returns:
        True iff Desktop connected to this clone in time. A new connection whose entry names
        no server ends the wait too, with False.
    """
    outcome = _wait(
        read_clients, repo_root, since=since, sleep=sleep, skip=skip, timeout=timeout, poll=poll
    )
    return outcome == "connected"


def _load(text):
    """Parse a config's text; blank means an empty config. Raises ValueError."""
    return {} if text is None or not text.strip() else json.loads(text)


def _dump(data, like=""):
    """2-space JSON, ending in a newline unless `like` (the file as read) didn't."""
    text = json.dumps(data, indent=2, ensure_ascii=False)
    return text if like.strip() and not like.endswith("\n") else text + "\n"


def _points_at(spec, server_py):
    args = spec.get("args") if isinstance(spec, dict) else None
    return isinstance(args, list) and any(str(a) in server_py for a in args)


def _entry_owner(spec, repo_root):
    """The ConfigEntry for an entry's settings, by the `…/mcp/server.py` in its args."""
    args = spec.get("args") if isinstance(spec, dict) else None
    args = [arg for arg in args if isinstance(arg, str)] if isinstance(args, list) else []
    # After a shell's `-c` comes a script, which can name anything.
    if not any(re.fullmatch(r"-\w*c", arg) for arg in args):
        for arg in args:
            if arg.startswith("/") and arg.endswith(_SERVER_PATH):
                folder = str(Path(arg).parents[1])
                ours = mcp_clients.same_folder(folder, repo_root)
                return ConfigEntry(THIS_INSTALL if ours else ANOTHER_INSTALL, folder)
    return ConfigEntry(UNKNOWN_SERVER, None)


def _parsed(text):
    """(a config's data, None), or (None, why nothing may be written to it)."""
    try:
        data = _load(text)
    except ValueError as exc:
        where = f" (line {exc.lineno}, column {exc.colno})" if hasattr(exc, "lineno") else ""
        return None, f"isn't valid JSON{where}"
    if not isinstance(data, dict):
        return None, "isn't a JSON object at the top level"
    if not isinstance(data.get("mcpServers", {}), dict):
        return None, "has an mcpServers that isn't an object"
    return data, None


def plan_config_merge(text, entry, repo_root, *, owner=_entry_owner):
    """Work out the edit to Desktop's config without writing anything.

    Only `mcpServers["embeddington-local"]` is added or updated. Every other key keeps its
    value (re-serialised as 2-space JSON in key order). Other entries that look like
    embeddington — the name contains "embeddington", or the args run this clone's
    server.py — are listed in `foreign` by name and left exactly as they are.

    Args:
        text: the config file's text, or None when the file doesn't exist.
        entry: the entry to install (see desktop_entry).
        repo_root: the clone root.
        owner: callable(spec, repo_root) -> ConfigEntry that says whose the entry of our name
            is. The folder of one that is ANOTHER_INSTALL becomes `replaces`.

    Returns:
        MergePlan. `ok` is False (and nothing may be written) when the text isn't valid
        JSON, or its top level or `mcpServers` isn't an object.
    """
    before = text or ""
    data, reason = _parsed(text)
    if reason:
        return MergePlan(False, before, before, False, [], reason)
    servers = data.get("mcpServers", {})

    root = Path(repo_root).absolute()
    server_py = {str(root / "mcp" / "server.py"), str((root / "mcp" / "server.py").resolve())}
    foreign = [
        name
        for name, spec in servers.items()
        if name != DESKTOP_KEY and ("embeddington" in name.lower() or _points_at(spec, server_py))
    ]
    existing = servers.get(DESKTOP_KEY)
    adopted = _points_at(existing, server_py)
    if existing == entry:
        return MergePlan(True, before, before, adopted, foreign, "")
    found = owner(existing, repo_root)
    replaces = found.folder if found.whose == ANOTHER_INSTALL else None
    data["mcpServers"] = {**servers, DESKTOP_KEY: entry}
    return MergePlan(True, before, _dump(data, like=before), adopted, foreign, "", replaces)


def plan_config_removal(text):
    """Work out how to take `embeddington-local`, and nothing else, out of Desktop's config.

    Whose it is isn't looked at here.

    Args:
        text: the config file's text, or None when the file doesn't exist.

    Returns:
        MergePlan, not `ok` as in `plan_config_merge`. Without such an entry nothing changes.
    """
    before = text or ""
    data, reason = _parsed(text)
    if reason:
        return MergePlan(False, before, before, False, [], reason)
    if DESKTOP_KEY not in data.get("mcpServers", {}):
        return MergePlan(True, before, before, False, [], "")
    del data["mcpServers"][DESKTOP_KEY]
    return MergePlan(True, before, _dump(data, like=before), False, [], "")


def _backup_path(path, now):
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%d-%H%M%S")
    candidate = path.with_name(f"{path.name}.embeddington-backup-{stamp}")
    n = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.embeddington-backup-{stamp}-{n}")
        n += 1
    return candidate


def _copy_whole(source, backup):
    """Copy a file's bytes alone, and leave no half of them behind."""
    try:
        shutil.copyfile(source, backup)
    except BaseException:
        backup.unlink(missing_ok=True)
        raise


def apply_config_merge(path, plan, *, now, on_windows=False):
    """Write a planned edit: backup first, then an atomic swap of the real file.

    The backup sits next to `path`. The new text goes to a temp file beside the resolved
    file and is `os.replace`d onto it, so a symlinked config stays a symlink and the file
    is never half-written. Its permissions are kept. A byte order mark isn't.

    Args:
        path: Desktop's config path.
        plan: an ok MergePlan from plan_config_merge or plan_config_removal.
        now: aware datetime for the backup's name.
        on_windows: whether the file is on a Windows drive. Linux can't set modes or times
            there, and a folder that isn't there isn't made.

    Returns:
        The backup's path, or None when there was no file to back up (it is created).

    Raises:
        ValueError: the plan isn't ok, or the file changed since it was planned.
        OSError: the backup or the write failed (the original is then untouched).
    """
    if not plan.ok:
        raise ValueError(f"refusing to write a config that {plan.reason}")
    path = Path(path)
    target = path.resolve()
    current = target.read_text(encoding="utf-8-sig") if target.exists() else ""
    if current != plan.before:
        raise ValueError("the config changed since it was previewed")

    backup = None
    mode = None
    if target.exists():
        backup = _backup_path(path, now)
        if on_windows:
            _copy_whole(target, backup)
        else:
            shutil.copy2(target, backup)
            mode = stat.S_IMODE(target.stat().st_mode)
    if not on_windows:
        target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(plan.after)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return backup


def _read_config(path):
    """(text or None, error or None) — an unreadable file is reported, never guessed at."""
    try:
        return path.read_text(encoding="utf-8-sig"), None  # Notepad can put a mark in front
    except FileNotFoundError:
        return None, None
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"couldn't be read ({exc.__class__.__name__})"


def _plan_for(path, entry, repo_root):
    text, error = _read_config(path)
    if error:
        return MergePlan(False, "", "", False, [], error)
    return plan_config_merge(text, entry, repo_root)


def _our_entry_present(plan):
    try:
        return DESKTOP_KEY in _load(plan.before).get("mcpServers", {})
    except (ValueError, AttributeError, TypeError):
        return False


def _shown_path(value):
    ours = isinstance(value, str) and value.startswith("/") and value.endswith(_SHOWN_PATHS)
    return value if ours else _HIDDEN


def _shown_env(key, value):
    ours = mcp_env.LIMITED_ENV.get(key) == value or key in _SHOWN_ENV and isinstance(value, str)
    return value if ours else _HIDDEN


def _shown_entry(spec):
    """Our own entry with every value the installer doesn't write hidden (an allowlist)."""
    if not isinstance(spec, dict):
        return _HIDDEN
    shown = dict.fromkeys(spec, _HIDDEN)
    if "command" in spec:
        shown["command"] = _shown_path(spec["command"])
    if isinstance(spec.get("args"), list):
        shown["args"] = [_shown_path(arg) for arg in spec["args"]]
    if isinstance(spec.get("env"), dict):
        shown["env"] = {key: _shown_env(key, value) for key, value in spec["env"].items()}
    return shown


def _shown(text):
    """The config as the preview shows it: our entry's own values, every other one hidden.

    Other entries can hold passwords and tokens, so only their names reach the screen. So
    can our own old entry, if someone edited it: see `_shown_entry`.
    """
    data = _load(text)
    shown = {key: _UNCHANGED for key in data if key != "mcpServers"}
    if "mcpServers" in data:
        shown["mcpServers"] = {
            name: _shown_entry(spec) if name == DESKTOP_KEY else _UNCHANGED
            for name, spec in data["mcpServers"].items()
        }
    return json.dumps(shown, indent=2, ensure_ascii=False)


def _preview(console, plan, path):
    console.print(f"\nThe change to {path}:", markup=False, highlight=False, soft_wrap=True)
    lines = difflib.unified_diff(
        _shown(plan.before).splitlines(),
        _shown(plan.after).splitlines(),
        "now",
        "after",
        lineterm="",
    )
    for line in lines:
        style = None
        if line.startswith("+") and not line.startswith("+++"):
            style = "green"
        elif line.startswith("-") and not line.startswith("---"):
            style = "red"
        console.print(line, style=style, markup=False, highlight=False, soft_wrap=True)
    if plan.before.strip() and _dump(_load(plan.before), like=plan.before) != plan.before:
        console.print(
            "[dim]The rest of the file is rewritten as plain 2-space JSON; every other "
            "entry keeps its value.[/dim]"
        )
    if plan.foreign:
        names = ", ".join(escape(name) for name in plan.foreign)
        console.print(f"[dim]Left alone (yours, never edited): {names}[/dim]")


def _print_manual(console, path, entry, *, replaces=None):
    if replaces is None:
        console.print("To add it by hand, put this inside [bold]mcpServers[/bold] in")
    else:
        console.print(
            f"To do it by hand, replace the {DESKTOP_KEY} entry inside [bold]mcpServers[/bold] in"
        )
    console.print(f"  {path}", markup=False, highlight=False, soft_wrap=True)
    snippet = f'"{DESKTOP_KEY}": ' + json.dumps(entry, indent=2)
    console.print(snippet, markup=False, highlight=False, soft_wrap=True)
    console.print("then quit Claude Desktop (Cmd+Q) and open it again.")


def _wait_with_enter(console, read_clients, repo_root, *, since, sleep, input_fn, on_outcome=None):
    """Wait for Desktop to connect while a background read lets Enter end the wait early.

    The read can't be cancelled, so when the wait ends some other way the pending read is
    finished with one more Enter. Left running, it would swallow the answer to whatever
    the installer asks next.

    `on_outcome(outcome)` runs as soon as the wait ends, before that Enter prompt, so the
    person reads the result ("✓ connected") first and the request to press Enter after it.
    """
    console.print("Waiting for Claude Desktop to connect… (press Enter to skip)")
    pressed = threading.Event()

    def listen():
        try:
            input_fn()
        except (EOFError, OSError, ValueError):
            return  # no keyboard to skip with; the wait runs to its end
        pressed.set()

    listener = threading.Thread(target=listen, name=ENTER_THREAD_NAME, daemon=True)
    listener.start()
    outcome = _wait(read_clients, repo_root, since=since, sleep=sleep, skip=pressed)
    if on_outcome is not None:
        on_outcome(outcome)
    if listener.is_alive() and not pressed.is_set():
        console.print("[dim]Press Enter to continue.[/dim]")
    listener.join()
    return outcome


def _extension_error(detail):
    return errors.SetupError(
        "EMB-53",
        f"Claude Desktop's extension couldn't be built or opened ({detail}).",
        "Your organization may block Claude Desktop extensions. Adding embeddington to "
        "Claude Desktop's config file works instead; I'll offer that next.",
    )


def _never_connected(after):
    fixes = {
        "extension": (
            "Claude Desktop may need a restart: quit it (Cmd+Q) and open it again. In its "
            "Settings > Extensions, check that embeddington is there and turned on. "
            "`embeddington status` shows when it connects."
        ),
        "config": (
            "Quit Claude Desktop (Cmd+Q) and open it again; `embeddington status` shows "
            "when it connects. Claude Desktop's Settings > Developer shows the server's "
            "own error if it won't start."
        ),
        "windows": (
            "Quit Claude Desktop in Windows completely, also its icon next to the clock, and open "
            "it again. Its Settings > Developer shows the server's own error if it won't start."
        ),
    }
    return errors.SetupError(
        "EMB-55",
        f"Claude Desktop didn't connect within {WAIT_TIMEOUT // 60} minutes.",
        fixes[after],
    )


def _report_connection(console, outcome, foreign):
    """Say that Desktop connected, or that nobody can tell to which server; else nothing."""
    if outcome == "connected":
        console.print("[green]✓[/green] Claude Desktop connected")
    if outcome != "unsure":
        return
    if not foreign:
        console.print(
            "[yellow]![/yellow] Claude Desktop reached an embeddington server, but I can't "
            "tell which one answered. `embeddington status` shows it after the next connection."
        )
        return
    names = ", ".join(escape(name) for name in foreign)
    console.print(
        "[yellow]![/yellow] Claude Desktop reached an embeddington server, but its config "
        f"also has your own {names}, so I can't tell which one answered. In Claude "
        f"Desktop's settings, check that {DESKTOP_KEY} is turned on."
    )


def _extension_route(console, run, repo_root, *, home, foreign, input_fn, read_clients, sleep, now):
    """Build and open the bundle, then wait. A DesktopResult, or None to fall back."""
    since = now()
    out_dir = state_paths.resolve_state_dir(os.environ, home) / "desktop"
    try:
        version = update_record.clone_version(repo_root, run)
        bundle = build_bundle(repo_root, out_dir, version, home=home)
    except OSError as exc:
        ui.show_error(console, _extension_error(f"couldn't write it: {exc.strerror or exc}"))
        return None
    if not open_bundle(run, bundle):
        ui.show_error(console, _extension_error("macOS wouldn't open it"))
        return None

    opened = "I opened Claude Desktop's install window. Click Install there to add embeddington."
    if NEEDS_RESTART:
        opened += " Desktop may need a restart."
    console.print(opened)
    console.print(
        'If Install is greyed out ("contact your organization owner"), your organization '
        "blocks extensions: press Enter here and answer no, and I'll add embeddington to "
        "Claude Desktop's config file instead."
    )
    outcome = _wait_with_enter(
        console,
        read_clients,
        repo_root,
        since=since,
        sleep=sleep,
        input_fn=input_fn,
        on_outcome=lambda got: _report_connection(console, got, foreign),
    )
    if outcome in ("connected", "unsure"):
        return DesktopResult("extension", outcome == "connected", foreign, outcome == "unsure")
    # Timed out, or Enter ended the wait. The extension may be installed and just not
    # started yet, and adding a config entry as well would register embeddington twice.
    # Or Desktop refused it (an organization block, a bundle it rejects), which shows only
    # inside Desktop's own window, and pressing Enter is the natural reaction. Only a
    # person can say which it is, so both endings ask.
    if ui.confirm(
        console,
        "Claude Desktop hasn't connected yet. Did you click Install in Claude Desktop's window?",
        default=True,
        input_fn=input_fn,
    ):
        if outcome == "timeout":
            ui.show_error(console, _never_connected("extension"))
        else:
            console.print(
                "[dim]Stopped waiting. `embeddington status` shows when Claude Desktop "
                "connects.[/dim]"
            )
        return DesktopResult("extension", False, foreign)
    console.print("Then I'll add embeddington to Claude Desktop's config file instead.")
    return None


def _config_route(console, run, info, repo_root, *, home, input_fn, read_clients, sleep, now):
    """Preview, back up and write our one entry; then offer a restart on its own yes."""
    entry = desktop_entry(repo_root, home=home)
    plan = _plan_for(info.config_path, entry, repo_root)
    if not plan.ok:
        ui.show_error(
            console,
            errors.SetupError(
                "EMB-54",
                f"Claude Desktop's config {plan.reason}, so I left it untouched.",
                "Fix the file (or move it aside) and run embeddington-setup again, or add "
                "the entry below by hand.",
            ),
        )
        _print_manual(console, info.config_path, entry)
        return DesktopResult("manual", False)
    if plan.after == plan.before:
        console.print("[green]✓[/green] Claude Desktop's config already has embeddington.")
    else:
        _preview(console, plan, info.config_path)
        question = "Add embeddington to Claude Desktop's config?"
        done = "Added embeddington to Claude Desktop's config."
        if plan.replaces is not None:
            question = "Point Claude Desktop's config at this embeddington?"
            done = "Claude Desktop's config now runs this embeddington."
        if not ui.confirm(console, f"{question} (backup first)", default=True, input_fn=input_fn):
            _print_manual(console, info.config_path, entry, replaces=plan.replaces)
            return DesktopResult("manual", False)
        try:
            backup = apply_config_merge(info.config_path, plan, now=now())
        except (OSError, ValueError) as exc:
            console.print(
                f"[yellow]Couldn't update Claude Desktop's config ({escape(str(exc))}); "
                "it is unchanged.[/yellow]"
            )
            _print_manual(console, info.config_path, entry, replaces=plan.replaces)
            return DesktopResult("manual", False)
        console.print(f"[green]✓[/green] {done}")
        if backup is not None:
            console.print(f"  The old one is saved as {backup}", markup=False, soft_wrap=True)

    if not ui.confirm(
        console, "Restart Claude Desktop now? (closes open chats)", input_fn=input_fn
    ):
        console.print("Quit Claude Desktop (Cmd+Q) and open it again when you're ready.")
        return DesktopResult("config", False)
    foreign = tuple(plan.foreign)
    since = now()
    if not restart_desktop(run, sleep=sleep):
        console.print(
            "[yellow]Couldn't restart Claude Desktop. Quit it (Cmd+Q) and open it "
            "again yourself.[/yellow]"
        )
        return DesktopResult("config", False)
    outcome = _wait_with_enter(
        console,
        read_clients,
        repo_root,
        since=since,
        sleep=sleep,
        input_fn=input_fn,
        on_outcome=lambda got: _report_connection(console, got, foreign),
    )
    if outcome in ("connected", "unsure"):
        return DesktopResult("config", outcome == "connected", foreign, outcome == "unsure")
    if outcome == "timeout":
        ui.show_error(console, _never_connected("config"))
    return DesktopResult("config", False)


def wait_after_config(console, read_clients, repo_root, *, since, sleep, input_fn):
    """Wait for Claude Desktop on Windows to connect, once its config has our entry.

    Args:
        console: rich Console.
        read_clients: zero-argument callable returning the MCP client record.
        repo_root: the clone root.
        since: aware datetime; only a connection after it counts.
        sleep: pause function.
        input_fn: prompt reader, whose Enter ends the wait.

    Returns:
        DesktopResult with route "config".
    """
    outcome = _wait_with_enter(
        console,
        read_clients,
        repo_root,
        since=since,
        sleep=sleep,
        input_fn=input_fn,
        on_outcome=lambda got: _report_connection(console, got, ()),
    )
    if outcome == "timeout":
        ui.show_error(console, _never_connected("windows"))
    return DesktopResult("config", outcome == "connected", (), outcome == "unsure")


def offer_desktop_wiring(
    console, run, repo_root, *, assume_yes, input_fn, home, platform, read_clients, sleep, now
):
    """Offer to add embeddington to Claude Desktop (macOS, interactive runs only).

    The extension route goes first: build the bundle, open Desktop's install window, wait
    for Desktop to connect (Enter ends the wait early). If the window can't be opened, or
    Desktop hasn't connected when the wait ends (timed out or skipped) and the person says
    they didn't click Install, the config route shows
    the exact change, asks, backs up and writes our one entry, then asks separately before
    restarting Desktop. A config that already holds our entry is refreshed there rather
    than doubled up with an extension; one that runs another folder's server is pointed here.
    Only a connection this clone's server answered is reported as ours (see
    DesktopResult.unsure).

    Args:
        console: rich Console.
        run: runner.run-compatible callable.
        repo_root: the clone root.
        assume_yes: unattended run; nothing is opened, read for writing or written.
        input_fn: prompt reader (also read on a background thread for Enter-to-skip).
        home: the user's home directory.
        platform: `sys.platform`-style name.
        read_clients: zero-argument callable returning the MCP client record.
        sleep: pause function (injected in tests).
        now: zero-argument callable returning an aware datetime.

    Returns:
        DesktopResult.
    """
    if platform != "darwin":
        return DesktopResult("unsupported", False)
    if assume_yes:
        return DesktopResult("skipped", False)
    info = detect_desktop(platform=platform, home=home)
    if not info.installed:
        return DesktopResult("not-installed", False)

    repo_root = Path(repo_root)
    plan = _plan_for(info.config_path, desktop_entry(repo_root, home=home), repo_root)
    if plan.ok and plan.after == plan.before and _our_entry_present(plan):
        console.print("[green]✓[/green] Claude Desktop's config already has embeddington.")
        server = desktop_server(read_clients, repo_root)
        return DesktopResult(
            "config", server == THIS_INSTALL, tuple(plan.foreign), server == UNKNOWN_SERVER
        )

    question, default = "Add embeddington to Claude Desktop?", True
    if plan.replaces is None:
        console.print(
            "Claude Desktop can search the graph too: I'll build a small extension and open "
            "Claude Desktop's own install window for it."
        )
    else:
        question = "Point Claude Desktop at this embeddington?"
        # Enter alone never takes Desktop away from an install that is still there.
        default = mcp_clients.is_gone(plan.replaces + _SERVER_PATH)
        console.print(
            f"Claude Desktop is set to run the embeddington in {plan.replaces}. I can change its "
            f"config to run this one, in {repo_root}.",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )
    if not ui.confirm(console, question, default=default, input_fn=input_fn):
        return DesktopResult("skipped", False)

    flow = {"input_fn": input_fn, "read_clients": read_clients, "sleep": sleep, "now": now}
    if not (plan.ok and _our_entry_present(plan)):
        result = _extension_route(
            console, run, repo_root, home=home, foreign=tuple(plan.foreign), **flow
        )
        if result is not None:
            return result
    return _config_route(console, run, info, repo_root, home=home, **flow)


def config_entry(path, repo_root):
    """Whose server the `embeddington-local` entry in Desktop's config runs. Read-only.

    Args:
        path: Desktop's config path.
        repo_root: the clone root.

    Returns:
        A ConfigEntry, or None when the file is absent, unreadable, not JSON, or has no such
        entry. An entry that names no clone's `mcp/server.py`, such as a wrapper script, is
        UNKNOWN_SERVER.
    """
    text, error = _read_config(path)
    if error or text is None:
        return None
    try:
        servers = _load(text).get("mcpServers", {})
    except (ValueError, AttributeError):
        return None
    if not isinstance(servers, dict) or DESKTOP_KEY not in servers:
        return None
    return _entry_owner(servers[DESKTOP_KEY], repo_root)


def config_has_our_entry(path, repo_root):
    """Whether Desktop's config has an `embeddington-local` entry that counts as this clone's.

    Args:
        path: Desktop's config path.
        repo_root: the clone root.

    Returns:
        False without one (see `config_entry`) and for one that runs another folder's server.
        One that can't tell counts as ours.
    """
    entry = config_entry(path, repo_root)
    return entry is not None and entry.whose != ANOTHER_INSTALL


def desktop_server(read_clients, repo_root):
    """Which server answered the connection that `desktop_status` calls "connected".

    Args:
        read_clients: zero-argument callable returning the MCP client record.
        repo_root: the clone root.

    Returns:
        "this install", "unknown" when the record names no server, or None when Desktop
        never connected or only other installs answered.
    """
    seen = _desktop_seen(read_clients(), repo_root)
    if not seen:
        return None
    return THIS_INSTALL if max(seen)[1] else UNKNOWN_SERVER


def desktop_status(home, platform, read_clients, repo_root):
    """One phrase for `embeddington status` and the doctor. Read-only.

    A Desktop connection on record wins: an extension install leaves no trace in the
    config, so the record is the only evidence of it. One that only another install answered
    doesn't count; one whose entry names no server does, and `desktop_server` says so. An
    entry in the config that runs another folder's server doesn't count either.

    Args:
        home: the user's home directory.
        platform: `sys.platform`-style name.
        read_clients: zero-argument callable returning the MCP client record.
        repo_root: the clone root.

    Returns:
        "connected <ISO>", "wired, never connected", "not wired", "not installed" or
        "unsupported".
    """
    if platform != "darwin":
        return "unsupported"
    seen = _desktop_seen(read_clients(), repo_root)
    if seen:
        return f"connected {max(seen)[2]}"
    info = detect_desktop(platform=platform, home=home)
    if not info.installed:
        return "not installed"
    signal = INSTALL_SIGNAL is not None and (Path(home) / INSTALL_SIGNAL).exists()
    if signal or config_has_our_entry(info.config_path, repo_root):
        return "wired, never connected"
    return "not wired"


# --- the offer on update, and remembering a "no" (#164 F6) ------------------------------

# What a person runs to be offered Claude Desktop again, after saying no on an update.
OFFER_COMMAND = "embeddington-setup --desktop"
# In the state dir: present once someone declined the offer an interactive update made.
DECLINE_NAME = "desktop_offer_declined.json"


def _decline_path(env, home):
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    return state_paths.resolve_state_dir(env, home) / DECLINE_NAME


def offer_declined(env=None, home=None):
    """True once someone declined the Claude Desktop offer an update made. Read-only.

    Args:
        env: environment mapping the state dir resolves from (default: os.environ).
        home: the user's home directory (default: Path.home()).

    Returns:
        Whether the decline marker is in the state dir. False when it can't be looked for
        (a folder this user may not open): being asked again is harmless.
    """
    try:
        return _decline_path(env, home).is_file()
    except OSError:
        return False


def remember_decline(env=None, home=None, now=None):
    """Note in the state dir that the update's Desktop offer was declined. Never raises.

    Updates then stop asking; `OFFER_COMMAND` still makes the offer on request. A marker
    that can't be written only means the next interactive update asks again.

    Args:
        env: environment mapping the state dir resolves from (default: os.environ).
        home: the user's home directory (default: Path.home()).
        now: an aware datetime to record (default: UTC now).
    """
    now = datetime.now(timezone.utc) if now is None else now
    path = _decline_path(env, home)
    body = json.dumps({"declined_at": now.replace(microsecond=0).isoformat()}) + "\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    except OSError:
        pass
