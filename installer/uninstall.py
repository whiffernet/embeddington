"""Interactive uninstall: remove what embeddington owns, name what it merely uses.

Safety rules (spec §7 + critique): manifest first; per-item consent defaulting to No;
inspection before any volume deletion (foreign Qdrant collections / Arango databases
are named and must be interactively acknowledged); the data volumes require typing
`delete`; --yes never reads input and never deletes data without --really-delete-data
(and never deletes a clone with edits, untracked files or a git stash at all). Unattended, the
data volumes go only when the container runtime listed them and each store that has one was
looked into in this run, with nothing foreign in it. A store that answers without a volume in
that list may be served by another runtime, so its data isn't gone either. While any
of that is open, the containers, the state dir, the command and the clone stay: without those
nothing could look into the stores again, or uninstall later. Beside a run that is changing the
install, nothing is removed (EMB-94). Every destructive action is
rc-checked into removed/failed; shared runtimes are never removed.
"""

import json
import os
import shlex
import shutil
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

from rich.markup import escape

from consumer import state_paths
from installer import (
    background,
    claude_step,
    desktop,
    import_step,
    launchd,
    mcp_clients,
    path_shim,
    port_owner,
    schedule,
    state,
    ui,
    windows_task,
    windows_uninstall,
)
from installer.cron import CRON_MARKERS, strip_cron_lines
from installer.engine import display
from installer.errors import SetupError
from installer.runner import TimeoutExpired

KNOWN_QDRANT_COLLECTIONS = {"technology"}
# DATABASE names, not collection names -- foreign-data detection for Arango
# (inspect_stores, below) only ever asks `list_databases()`, never enumerates
# collections inside a known database. That makes this set schema-generation-agnostic
# by construction: whether `technology_kg` holds the v2 collections, the v3 ones (see
# Task 5's `embeddington.apply.schema_names`), or both mid-cutover, it is still exactly
# one known database and never reads as foreign. See
# tests/installer/test_uninstall.py::test_a_v3_schema_technology_kg_is_not_foreign.
KNOWN_ARANGO_DBS = {"technology_kg", "_system"}

CRONTAB_UNREAD = (
    "Your crontab couldn't be read, so an embeddington line may still be in it. "
    "Look with `crontab -e`."
)
_TASK_UNSEEN = "{why}, so an embeddington task may be left in " + windows_task.WHERE + ". {delete}"
# How long measuring one folder, or asking for the volumes' names, may keep the first question
# waiting.
LOOK_SECONDS = 30
_LOOK = {"timeout": LOOK_SECONDS, "own_session": True}  # what runs out ends with all it started
SIZE_UNREAD = "size couldn't be read"
VOLUMES_UNREAD = (
    f"Your container runtime didn't answer within {LOOK_SECONDS} seconds, so the names of the "
    "volumes couldn't be read."
)
# What follows from it: for a person who is asked, and for an unattended run.
USUAL_NAMES = (
    "The questions below are about the usual ones: consumer_qdrant_storage, "
    "consumer_arango_data and consumer_embed_models."
)
ALL_KEPT = "All of them are kept, the search model's too."
STAYS = (
    "The containers, the search model's volume, the state folder, the embeddington command and "
    "the clone stay too, so that you can still uninstall."
)
# Each store's data volume and the search model's, by how compose ends their names.
_VOLUMES = {"Qdrant": "_qdrant_storage", "ArangoDB": "_arango_data", "cache": "_embed_models"}
# Each store's port, and an address that anything there answers.
_STORES = {
    "Qdrant": (6333, f"{import_step.QDRANT_URL}/collections"),
    "ArangoDB": (8529, f"{import_step.ARANGO_URL}/_api/version"),
}
# Why nothing on their ports was looked into, and what to do first: another's, or not known whose.
_ANOTHERS = (
    "what answers on their ports may be another server, through a tunnel perhaps",
    "close what answers on ports 6333 and 8529 in their place",
)
_UNCHECKED = (
    "I couldn't check that what answers on their ports is this install's",
    "wait a minute and check that `docker compose ps` answers in the consumer folder",
)
NOTHING_REMOVED = "Nothing was removed."
_WORDS = {"data": "irreversible", "safe": "recoverable", "info": "info"}


@dataclass(frozen=True)
class ManifestItem:
    key: str
    label: str
    detail: str
    kind: str  # "safe" (recoverable) | "data" (irreversible) | "info" (never offered)

    @property
    def word(self):
        """What a person reads for `kind`."""
        return _WORDS[self.kind]


@dataclass(frozen=True)
class Survey:
    """What an uninstall would ask about, read without changing anything.

    Attributes:
        items: The `ManifestItem`s, in the order they are listed.
        crontab_text: The crontab, "" when there is none or it couldn't be read.
        unseen: A sentence for each thing that couldn't be read, so that `items` may miss it.
        desktop_steps: What to do in Claude Desktop by hand (see `desktop_removal_steps`).
        on_windows: Claude on Windows; its own ``unseen`` is part of ``unseen``.
    """

    items: list
    crontab_text: str
    unseen: list
    desktop_steps: list
    on_windows: windows_uninstall.OnWindows


class Look(NamedTuple):
    """What a look inside both stores found.

    Attributes:
        foreign: What isn't embeddington's, from every store that could be read.
        unread: The stores that are running but couldn't be read (they refused us, or
            answered something else).
        read: The stores that were read. What is in any other one is unknown, not clean.
    """

    foreign: list
    unread: list
    read: list


def inspect_stores(http_get, list_databases):
    """Look inside both stores, each on its own: one that fails hides nothing of the other.

    Returns:
        A `Look`.
    """

    def qdrant():
        status, body = http_get(f"{import_step.QDRANT_URL}/collections")
        if status != 200:
            raise ValueError(f"HTTP {status}")
        names = {c["name"] for c in json.loads(body)["result"]["collections"]}
        return [f"qdrant collection: {n}" for n in sorted(names - KNOWN_QDRANT_COLLECTIONS)]

    def arango():
        return [f"arango db: {n}" for n in sorted(set(list_databases()) - KNOWN_ARANGO_DBS)]

    foreign, unread, read = [], [], []
    for name, look in (("Qdrant", qdrant), ("ArangoDB", arango)):
        try:
            foreign += look()
            read.append(name)
        except Exception:  # noqa: BLE001 - any failure means this store wasn't read
            if _answers(http_get, name):
                unread.append(name)
    return Look(foreign, unread, read)


def _answers(http_get, store):
    """Whether anything at all is on this store's port."""
    try:
        http_get(_STORES[store][1])
    except OSError as exc:
        return not port_owner.refused(exc)
    return True


def list_volumes(run):
    """The names of all volumes, from docker itself.

    [CRITIC] compose prefixes volumes with the project name (default: the compose
    file's directory, `consumer`), but COMPOSE_PROJECT_NAME changes it — a hardcoded
    `consumer_*` rm would silently no-op while the receipt claimed deletion.

    Args:
        run: The command runner.

    Returns:
        The names, or None when docker couldn't list them (it is off, or not installed).

    Raises:
        TimeoutExpired: docker didn't answer in time.
    """
    res = run(["docker", "volume", "ls", "-q"], **_LOOK)
    return res.out.split() if res.rc == 0 else None


def _own_volumes(names, *, guess):
    """The stack's own among ``names``, by `_VOLUMES`' keys.

    With ``guess``, one that isn't there has its default name: for a person, who sees it first.
    """
    return {
        key: [n for n in names if n.endswith(suffix)] or [f"consumer{suffix}"] * guess
        for key, suffix in _VOLUMES.items()
    }


def dirty_files(run, repo_root):
    """What the clone holds that may be nowhere else, for a person to read.

    The entries of git's stash come first, whoever made them: an approved `edits-aside`
    leaves the clone clean and the edits only there. The modified and untracked files follow.

    Args:
        run: The command runner.
        repo_root: The clone.

    Returns:
        ``(lines, total)``: the first 20 lines, and how many there are.
    """
    stash = run(["git", "stash", "list"], cwd=repo_root, errors="replace")
    if stash.rc == 0:
        entries = [display.one_line(entry, limit=120) for entry in stash.out.split("\n")]
        lines = [f"set aside in git's stash: {entry}" for entry in entries if entry]
    else:
        lines = ["whatever is in git's stash, which couldn't be read"]
    res = run(["git", "status", "--porcelain"], cwd=repo_root)
    if res.rc == 0:
        lines += [line[3:] for line in res.out.splitlines() if line.strip()]
    else:
        lines.append("any files you edited or added, which git couldn't list")
    return lines[:20], len(lines)


def desktop_removal_steps(home, platform, read_clients, repo_root):
    """What to tell the user to remove from Claude Desktop, or [] when there is nothing.

    Uninstall never edits Desktop's config: these are steps for a person. Claude Desktop
    counts as wired when its config has an `embeddington-local` entry, unless that runs the
    server of another clone that is still there, or when it has connected to this clone or to a
    server the record doesn't name (an extension install leaves no trace in the config). One
    that connected to a folder that is gone counts too: it points nowhere, whoever it belonged
    to. macOS only.

    Args:
        home: the user's home directory.
        platform: `sys.platform`-style name.
        read_clients: zero-argument callable returning the MCP client record.
        repo_root: the clone root.

    Returns:
        Plain-language steps, in order; empty off macOS or when Desktop never had it.
    """
    if platform != "darwin":
        return []
    config_path = Path(home) / desktop.CONFIG_RELPATH
    entry = desktop.config_entry(config_path, repo_root)
    has_entry = entry is not None and (
        entry.whose != desktop.ANOTHER_INSTALL
        or mcp_clients.is_gone(Path(entry.folder) / "mcp" / "server.py")
    )
    clients = read_clients()
    connected = desktop.desktop_server(lambda: clients, repo_root) or any(
        mcp_clients.names_a_gone_folder(clients.get(name, {}))
        for name in desktop.DESKTOP_CLIENT_NAMES
    )
    if not (has_entry or connected):
        return []
    steps = ["In Claude Desktop, open Settings > Extensions; if embeddington is there, remove it."]
    if has_entry:
        steps.append(
            f'In {config_path}, delete the "{desktop.DESKTOP_KEY}" entry inside '
            '"mcpServers" and leave the rest of the file as it is. '
            'If that leaves a comma right before a "}", delete the comma too.'
        )
    steps.append("Then quit Claude Desktop (Cmd+Q) and open it again.")
    return steps


def build_manifest(
    repo_root,
    run,
    *,
    env=None,
    home=None,
    crontab_text=None,
    platform=None,
    read_clients=None,
    task=None,
    on_windows=None,
):
    """Everything embeddington owns on this machine, with best-effort sizes.

    Volume sizes are labeled estimates (measuring named volumes needs root on the
    docker dirs) — an announced deviation from the spec's "measured sizes"; the state
    dir and clone ARE measured via du. Claude Desktop is listed (never offered for
    removal: uninstall doesn't edit its config) when it still knows about embeddington.
    ``task`` is the state of our task in Windows, as `schedule.task` gives it; None off WSL2.
    ``on_windows`` is the `windows_uninstall.OnWindows` whose entries are listed.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    platform = sys.platform if platform is None else platform
    if read_clients is None:

        def read_clients():
            return mcp_clients.read_clients(env=env, home=home)

    state_dir = state_paths.resolve_state_dir(env, home)

    def du(path):
        try:
            res = run(["du", "-sh", str(path)], **_LOOK)
            return res.out.split()[0] if res.rc == 0 and res.out.split() else SIZE_UNREAD
        except Exception:
            return SIZE_UNREAD

    items = []
    if crontab_text and any(m in crontab_text for m in CRON_MARKERS):
        items.append(ManifestItem("cron", "daily-update crontab line", "1 line", "safe"))
    if platform == "darwin" and launchd.present(home):
        items.append(ManifestItem("launchd", "nightly-update launchd agent", "1 file", "safe"))
    if task in ("there", "off"):
        detail = "1 task" if task == "there" else "1 task, turned off in Windows"
        label = f"nightly-update task in {windows_task.WHERE}"
        items.append(ManifestItem("task", label, detail, "safe"))
    if claude_step.user_scope_present(run):
        items.append(
            ManifestItem(
                "mcp-registration",
                f"Claude MCP registration ({claude_step.USER_SCOPE_NAME})",
                "1 entry, user scope",
                "safe",
            )
        )
    if on_windows:
        items += [ManifestItem(*row) for row in on_windows.rows()]
    owned = path_shim.owned_items(home)
    if owned:
        items.append(
            ManifestItem(
                "path-shim", "the embeddington command and its PATH line", ", ".join(owned), "safe"
            )
        )
    items.append(
        ManifestItem(
            "containers",
            "docker containers (qdrant, arango, embed)",
            "stopped & removed, images kept",
            "safe",
        )
    )
    items.append(
        ManifestItem(
            "embed_models",
            "embed_models volume (bge-m3 model cache)",
            "~2 GB (estimate), re-downloads on reinstall",
            "safe",
        )
    )
    items.append(
        ManifestItem(
            "data_volumes",
            "qdrant_storage + arango_data volumes (THE knowledge graph)",
            "re-import costs ~1 GB",
            "data",
        )
    )
    if state_dir.exists():
        items.append(ManifestItem("state", f"state dir {state_dir}", du(state_dir), "safe"))
    items.append(
        ManifestItem(
            "mcp", "MCP server deps (inside the clone's .venv)", "removed with the clone", "info"
        )
    )
    if desktop_removal_steps(home, platform, read_clients, repo_root):
        items.append(
            ManifestItem(
                "desktop",
                "embeddington in Claude Desktop",
                "remove it in Claude Desktop yourself; steps at the end",
                "info",
            )
        )
    items.append(ManifestItem("clone", f"the clone at {repo_root}", du(repo_root), "data"))
    return items


def survey(run, repo_root, *, env, home, platform, read_clients=None, crontab_text=None):
    """Look at what embeddington has on this machine. Asks, changes and prints nothing.

    The command lists this before its questions, and the app shows it before it hands over to
    the command. Neither the stores nor the container runtime are asked anything.

    Args:
        run: The command runner.
        repo_root: The clone.
        env: The environment that says where the state folder is.
        home: The home directory.
        platform: `sys.platform`-style name.
        read_clients: Zero-argument callable returning the MCP client record; the real one's
            reader by default.
        crontab_text: The crontab, when it is already known.

    Returns:
        A `Survey`.
    """
    home = Path(home)
    if read_clients is None:

        def read_clients():
            return mcp_clients.read_clients(env=env, home=home)

    # Before anything is removed: once Windows has answered, a later failure is an error.
    task = schedule.task(run, env=env).state if platform == "wsl2" else None
    # Not known isn't empty: the list would leave a line out without a word. Where there is only
    # cron, a crontab that can't be read is mostly one that isn't used.
    unseen = []
    if crontab_text is None:
        try:
            if (platform == "darwin" or task not in (None, "no-windows")) and (
                schedule.crontab_unreadable(run)
            ):
                unseen.append(CRONTAB_UNREAD)
            res = run(["crontab", "-l"])
            crontab_text = res.out if res.rc == 0 else ""
        except TimeoutExpired:
            unseen, crontab_text = [CRONTAB_UNREAD], ""
    on_windows = windows_uninstall.OnWindows(run, repo_root, platform=platform, env=env, home=home)
    unseen += on_windows.unseen
    why = {
        "unknown": f"{windows_task.WHERE} gave no answer",
        "no-windows": "No Windows program can be started from here",
    }.get(task)
    if why:
        unseen.append(_TASK_UNSEEN.format(why=why, delete=schedule.delete_task(run, env=env)))
    items = build_manifest(
        repo_root,
        run,
        env=env,
        home=home,
        crontab_text=crontab_text,
        platform=platform,
        read_clients=read_clients,
        task=task,
        on_windows=on_windows,
    )
    steps = desktop_removal_steps(home, platform, read_clients, repo_root)
    return Survey(items, crontab_text, unseen, steps, on_windows)


def _rm_volumes(run, names):
    """docker volume rm, rc-checked — a failed rm must never be reported as removed."""
    return run(["docker", "volume", "rm", *names]).rc == 0


def _went(removed, failed, unseen):
    """A sentence on what a run removed although the data stays; "" when that is nothing."""
    schedules = {"cron", "launchd", "task"}
    gone = []
    if schedules & set(removed) and not schedules & set(failed) and not unseen:
        gone.append("the nightly update")
    if "mcp-registration" in removed:
        gone.append("Claude Code's connection")
    if windows_uninstall.CODE_KEY in removed:
        gone.append("Claude Code's connection on Windows")
    what = " and ".join(filter(None, [", ".join(gone[:-1]), *gone[-1:]]))
    return what and f"{what[0].upper()}{what[1:]} {'are' if len(gone) > 1 else 'is'} removed."


class _BesideARun:
    """Looks for a run that is changing the install that is about to go.

    It would go on in a state folder and a clone that aren't there any more, and write into
    them again. One can start while the questions wait, so this looks twice.
    """

    def __init__(self, console, env, home, input_fn):
        """``input_fn`` is None when nobody can be asked."""
        self._console, self._env, self._input_fn = console, env, input_fn
        self._state_dir = state_paths.resolve_state_dir(env, home)
        self._removing = self._told_to_go_on = False

    def before_the_first_removal(self):
        """Look again, once: from the first removal on, the uninstall goes through."""
        if not self._removing:
            self()
            self._removing = True

    def __call__(self):
        """Raise EMB-94 beside a run, or when that can't be told and nobody says to go on."""
        from consumer.releases.lock import install_lock_taken

        # Each on its own: one that can't be read must not hide that the other is held.
        unread, taken = None, False
        try:
            background.refuse_beside(self._state_dir, self._env, untouched=NOTHING_REMOVED)
        except OSError as exc:
            unread = exc
        try:
            taken = install_lock_taken(self._state_dir)
        except OSError as exc:
            unread = unread or exc
        if taken:
            raise SetupError(
                "EMB-94",
                f"Another embeddington change is running on this computer. {NOTHING_REMOVED}",
                "Wait for it to finish, then uninstall again.",
            )
        if unread is not None:
            self._ask_to_go_on(unread)

    def _ask_to_go_on(self, exc):
        """What can't be read must not make an uninstall impossible: a person may go on."""
        if self._told_to_go_on:
            return
        unsure = f"I can't tell whether an install or update is running: {exc}."
        if self._input_fn is not None:
            display.say(self._console, unsure)
            self._told_to_go_on = ui.confirm(
                self._console,
                "If one is, it can fail half way and leave files behind. Uninstall anyway?",
                input_fn=self._input_fn,
            )
        if not self._told_to_go_on:
            ask = path_shim.person_command("uninstall", env=self._env)
            raise SetupError(
                "EMB-94",
                f"{unsure} {NOTHING_REMOVED}",
                f"Check that {self._state_dir} can be read, then uninstall again. Or run {ask}, "
                "without --yes, and say there that you want to go on.",
            )


def _self_delete(console, repo_root, *, mkstemp, execv, farewell=()):
    """Hand the clone's deletion to a throwaway script (we're running from inside it).

    [CRITIC] mkstemp, never a fixed /tmp name (predictable paths are symlink-attack
    targets on shared boxes), and the clone path travels as "$1" — never interpolated
    into the script text, where an apostrophe in the path would break the quoting and
    delete the wrong directory. ``farewell`` are lines for after that, as further arguments.
    """
    fd, script = mkstemp(suffix=".sh", prefix="embeddington-farewell-")
    with os.fdopen(fd, "w") as handle:
        handle.write(
            "#!/bin/sh\n"
            "sleep 1\n"
            'rm -rf "$1"\n'
            "echo 'embeddington has left the building. The Dude abides.'\n"
            'rm -- "$0"\n'
            "shift\n"
            "[ $# -eq 0 ] || printf '%s\\n' \"$@\"\n"
        )
    # 0o700 is owner-only; the execute bit is required (this is a script) and mkstemp
    # created the file 0o600, so there is no permissive window. The nosemgrep waives
    # python.lang.security.audit.insecure-file-permissions (false positive here).
    os.chmod(script, 0o700)  # nosemgrep
    console.print(f"[dim]Handing off to {script} to remove the clone. So long, man.[/dim]")
    try:
        execv("/bin/sh", ["/bin/sh", str(script), str(repo_root), *farewell])
    except OSError:
        raise SetupError(
            "EMB-63",
            "The self-delete handoff failed.",
            f"Remove the clone yourself: rm -rf {shlex.quote(str(repo_root))}",
        )


def run_uninstall(
    console,
    run,
    repo_root,
    *,
    assume_yes,
    really_delete_data,
    env=None,
    home=None,
    http_get=None,
    list_databases=None,
    crontab_text=None,
    platform=None,
    read_clients=None,
    input_fn=input,
    rmtree=None,
    execv=None,
    mkstemp=None,
):
    """Walk the manifest with per-item consent; return 0 (a skipped item is not an error).

    Args:
        console / run / repo_root: as elsewhere.
        assume_yes: unattended — no prompt is EVER read (there is no stdin to read).
            Safe items default-remove; data items are kept unless really_delete_data.
        really_delete_data: unlocks unattended deletion of the data volumes (only when they
            were looked into and hold nothing foreign) and the clone (only when git is clean
            and no data volume stays). See the module's docstring.
        env / home: state-dir resolution seams.
        http_get / list_databases: store-inspection seams (production: runner.http_get
            and a python-arango _system databases() call built from consumer/.env).
        crontab_text: injected crontab contents (production: `crontab -l`).
        input_fn / rmtree / execv / mkstemp: prompt + destruction seams (production:
            input, shutil.rmtree, os.execv, tempfile.mkstemp).

    Returns:
        0 — a declined or failed item lands in the receipt, not the exit code.

    Raises:
        SetupError: EMB-94, before anything is removed: an install, an update or another change
            is running, or that can't be told and nobody said to go on. EMB-63 when the clone
            couldn't be handed over for deletion.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    platform = sys.platform if platform is None else platform
    rmtree = shutil.rmtree if rmtree is None else rmtree
    execv = os.execv if execv is None else execv
    mkstemp = tempfile.mkstemp if mkstemp is None else mkstemp
    repo_root = Path(repo_root)
    beside = _BesideARun(console, env, home, None if assume_yes else input_fn)
    beside()

    if http_get is None:
        from installer import runner as _runner

        http_get = _runner.http_get
    if list_databases is None:
        list_databases = _production_list_databases(repo_root)

    ui.rule(console, "Uninstall — the manifest")
    # Read before anything is removed: the client record lives in the state dir.
    found = survey(
        run,
        repo_root,
        env=env,
        home=home,
        platform=platform,
        read_clients=read_clients,
        crontab_text=crontab_text,
    )
    for sentence in found.unseen:  # whole: they have commands to copy
        sentence = display.clean(sentence)
        console.print(sentence, style="yellow", markup=False, highlight=False, soft_wrap=True)
    for item in found.items:
        color = {"data": "red", "safe": "green", "info": "dim"}[item.kind]
        tag = f"[{color}]{item.word}[/{color}]"
        label, detail = (escape(display.clean(text)) for text in (item.label, item.detail))
        console.print(f"  • {label}  [dim]({detail})[/dim]  {tag}")
    console.print()

    with_data = assume_yes and really_delete_data
    try:
        names, late = list_volumes(run), False
    except TimeoutExpired:
        names, late = None, True
        so = ALL_KEPT if assume_yes else USUAL_NAMES
        console.print(f"[yellow]{VOLUMES_UNREAD} {so}[/yellow]")
    volumes = _own_volumes(names or [], guess=not with_data)
    data = [name for store in _STORES for name in volumes[store]]
    # [CRITIC] Look inside the stores BEFORE anything stops them. Inspection talks to
    # Qdrant and Arango over their published ports, so running it after the `docker
    # compose down` step below meant it could never succeed on a run that accepted that
    # step — inspected came back False every time, foreign was always empty, and the
    # guard that keeps volumes holding somebody else's collections was unreachable in
    # exactly the runs it exists for. The EMB-61 warning still fired, so the failure
    # announced itself; what was missing was the check it was warning about.
    unseen, fix_first = "daemon down?", None
    try:
        port_owner.require_ours(run, http_get, repo_root)
        foreign, unread, read = inspect_stores(http_get, list_databases)
        if unread:
            unseen = f"{' and '.join(unread)} answered, but wouldn't let me in"
            fix_first = "check the password in consumer/.env"
    except SetupError as err:  # what answers may not be ours: it says nothing about our volumes
        foreign, read = [], []
        unseen, fix_first = _ANOTHERS if err.fix == port_owner.FIX else _UNCHECKED
    # A login doesn't show whose ArangoDB it is: another one may have the same password.
    if with_data and "ArangoDB" in read:
        services = state.running_services(run, repo_root)
        if services is None or "arango" not in services:
            read.remove("ArangoDB")
            unseen, fix_first = _UNCHECKED if services is None else _ANOTHERS
    if late:  # unattended, nothing goes by a name that is only a guess
        fix_first = " and ".join(filter(None, ["restart your container runtime", fix_first]))
    elif with_data and names is None:
        fix_first = " and ".join(filter(None, ["start your container runtime", fix_first]))
    # [CRITIC] Unattended, data goes only when it was looked into: "nothing answers" isn't "nothing
    # is in it". The containers then stay too, or there would be nothing to look into next time.
    unseen_in = [store for store in _STORES if volumes[store] and store not in read]
    doubled = [store for store in _STORES if len(volumes[store]) > 1]  # only one is mounted
    elsewhere = [  # another runtime may serve these, with the volume that isn't in the list
        store
        for store in _STORES
        if names is not None and not volumes[store] and _answers(http_get, store)
    ]
    keep_all = with_data and bool(names is None or foreign or unseen_in or doubled or elsewhere)
    start = path_shim.person_command("start", env=env)
    ask = path_shim.person_command("uninstall", env=env)
    same = path_shim.person_command("uninstall", "--yes", "--really-delete-data", env=env)
    again = (
        f"start embeddington ({start}), wait until it runs, then run {same} again. Or run it "
        "without --yes, where you can delete the data unseen."
    )
    # [CRITIC] _own_volumes suffix-matches and can over-match a second compose
    # project's stopped volume; naming the resolved list at BOTH the prompt and the
    # receipt makes an over-match visible before and after, not just discoverable by
    # re-running `docker volume ls`.
    data_label = f"data_volumes ({', '.join(data)})"
    keys = {i.key for i in found.items}
    schedule_unseen = len(found.unseen) > len(found.on_windows.unseen)
    removed, kept, failed = [], [], []

    def record(key, ok):
        """``ok`` is None for what stays because it isn't ours any more."""
        (kept if ok is None else removed if ok else failed).append(key)

    def offer(key, prompt, action, *, default=False):
        if key not in keys:
            return
        if ui.confirm(console, prompt, default=default, assume_yes=assume_yes, input_fn=input_fn):
            beside.before_the_first_removal()
            record(key, action())
        else:
            kept.append(key)

    # 1. crontab line
    def rm_cron():
        new_tab = strip_cron_lines(found.crontab_text)
        with tempfile.NamedTemporaryFile("w", suffix=".cron", delete=False) as f:
            f.write(new_tab)
        if run(["crontab", f.name]).rc != 0:
            ui.show_error(
                console,
                SetupError(
                    "EMB-62",
                    "Rewriting your crontab failed.",
                    "Run `crontab -e` and remove the embeddington line yourself.",
                ),
            )
            return False
        return True

    offer("cron", "Remove the daily-update crontab line?", rm_cron, default=assume_yes)

    # 1a. a Mac's launchd agent: unloaded and deleted while the clone is still there
    def rm_agent():
        try:
            launchd.remove(run, home=home)
        except SetupError as err:
            ui.show_error(console, err)
            return False
        return True

    offer("launchd", "Remove the nightly-update launchd agent?", rm_agent, default=assume_yes)

    # 1a'. the task in Windows, which would go on starting WSL2 every night for nothing
    def rm_task():
        try:
            schedule.remove_task(run, env=env, home=home)
        except SetupError as err:
            ui.show_error(console, err)
            return False
        return True

    prompt = f"Remove the nightly-update task in {windows_task.WHERE}?"
    offer("task", prompt, rm_task, default=assume_yes)

    # 1b. the user-scope MCP registration — ours, and nothing else's: it is removed by
    # our own name, so a registration the user added by hand is never touched.
    offer(
        "mcp-registration",
        f"Remove the Claude MCP registration ({claude_step.USER_SCOPE_NAME})?",
        lambda: claude_step.remove_user_scope(run),
        default=assume_yes,
    )

    # 1b'. our entries in Claude on Windows. Claude Desktop's file changes only on a person's yes.
    on_windows = found.on_windows
    if on_windows.asks_about_code():
        offer(
            windows_uninstall.CODE_KEY,
            on_windows.code_question(),
            lambda: on_windows.take_code(console),
            default=assume_yes,
        )
    if windows_uninstall.DESKTOP_KEY in keys and assume_yes:
        on_windows.keep_desktop()
        kept.append(windows_uninstall.DESKTOP_KEY)
    elif windows_uninstall.DESKTOP_KEY in keys:
        on_windows.show_desktop(console)
        offer(
            windows_uninstall.DESKTOP_KEY,
            windows_uninstall.DESKTOP_QUESTION,
            lambda: on_windows.take_desktop(console, now=datetime.now(timezone.utc)),
        )

    # 1c. the `embeddington` shim and the PATH block we added: only what carries our marker
    def rm_shim():
        path_shim.remove_shim_and_profile_block(home)
        return not path_shim.owned_items(home)  # rc-checked: anything left is a failure

    def unattended_shim():
        """Unattended runs never edit a shell profile: only our shim goes."""
        if "path-shim" not in keys:
            return
        if path_shim.owned_shims(home):
            beside.before_the_first_removal()
            path_shim.remove_shim_and_profile_block(home, profiles=False)
            record("path-shim", not path_shim.owned_shims(home))
        else:
            kept.append("path-shim")
        for profile in path_shim.owned_profiles(home):
            console.print(
                f"  {profile} still has the two lines embeddington added "
                f"({path_shim.PROFILE_MARKER} / {path_shim.PROFILE_EXPORT}); "
                "unattended mode doesn't edit shell profiles, so delete them by hand."
            )

    if keep_all:
        kept.extend(k for k in ("path-shim", "containers", "embed_models") if k in keys)
    elif with_data:
        pass  # only after the data volumes: if they can't be removed, the command stays
    elif assume_yes:
        unattended_shim()
    else:
        offer(
            "path-shim",
            "Remove the embeddington command and the PATH line we added to your shell profile?",
            rm_shim,
            default=False,
        )

    # 2. containers
    if not keep_all:
        offer(
            "containers",
            "Stop and remove the containers (docker compose down)?",
            lambda: run(["docker", "compose", "down"], cwd=repo_root / "consumer").rc == 0,
            default=assume_yes,
        )

    # 3. embed_models cache volume (recoverable -> ordinary y/N)
    if keep_all:
        pass  # noted above
    elif assume_yes and late:
        kept.append("embed_models")
    elif volumes["cache"]:
        offer(
            "embed_models",
            "Remove the embed_models volume (~2 GB, re-downloads on reinstall)?",
            lambda: _rm_volumes(run, volumes["cache"]),
            default=assume_yes,
        )

    # 4. data volumes — acknowledgment, typed delete (inspected up front, while the
    # stores were still answering)
    if len(read) < len(_STORES) and (keep_all or not with_data):
        # EMB-61's registered condition, shown with its code (non-fatal warning).
        look = (
            "For an inspected deletion: cd consumer && docker compose up -d, re-run the uninstall."
        )
        if unseen == _UNCHECKED[0]:
            look = f"{_UNCHECKED[1].capitalize()}, then re-run the uninstall."
        ui.show_error(
            console,
            SetupError(
                "EMB-61",
                f"I couldn't look inside the stores ({unseen}), so I can't prove the "
                "volumes hold only embeddington data.",
                "An unattended uninstall deletes no data unseen. What to do is below."
                if with_data
                else f"{look} Or proceed knowing the contents are unverified.",
            ),
        )

    keep_way = keep_all  # whether what it takes to uninstall later stays
    if assume_yes:
        # [CRITIC] Unattended mode NEVER reads a prompt here. Foreign data is never
        # acknowledged on the user's behalf — not even with --really-delete-data.
        if foreign:
            console.print(
                "[bold yellow]Foreign data found — data volumes KEPT "
                "(unattended mode never acknowledges foreign-data "
                "destruction):[/bold yellow]"
            )
            for name in foreign:
                console.print(f"    • {name}")
        if keep_all:
            kept.append("data_volumes")
            for store in doubled:
                display.say(
                    console,
                    f"Data volumes KEPT: more than one volume could be {store}'s "
                    f"({', '.join(volumes[store])}), and only the one in use can be looked into. "
                    "One of them may be another project's: `docker volume rm NAME` removes just "
                    "one, and an uninstall without --yes removes them all.",
                )
            for store in elsewhere:
                display.say(
                    console,
                    f"Something answers on port {_STORES[store][0]}, {store}'s, but your container "
                    "runtime has no volume for it.",
                )
            if elsewhere:
                way = (
                    "Check which container runtime is selected (`docker context ls`), then run "
                    f"{same} again. If what answers isn't embeddington's, run {ask}, without "
                    "--yes: it asks about each item."
                )
            elif foreign or doubled:  # the same command would keep it again
                way = f"To delete this data too, run {ask}, without --yes: it asks you first."
            else:
                why = "your container runtime didn't list its volumes"
                if names is not None:
                    why = f"I couldn't look inside {' and '.join(unseen_in)}"
                way = (
                    f"Data volumes KEPT: {why}, and an unattended uninstall deletes no data "
                    f"unseen. To remove everything, {f'{fix_first}, ' if fix_first else ''}{again}"
                )
            went = _went(removed, failed, schedule_unseen)
            display.say(console, f"{way} {STAYS} {went}".rstrip())
        elif with_data and not data:
            console.print("  There are no data volumes.")
            unattended_shim()
        elif with_data:
            console.print("  volumes to delete: " + ", ".join(data))
            beside.before_the_first_removal()
            record(data_label, _rm_volumes(run, data))
            if data_label not in failed:
                unattended_shim()
            else:
                keep_way = True
                if "path-shim" in keys:
                    kept.append("path-shim")
                display.say(
                    console,
                    "The data volumes couldn't be removed, so the state folder, the embeddington "
                    "command and the clone stay. To remove everything, stop what else uses the "
                    f"volumes, {again}",
                )
        elif foreign:
            kept.append("data_volumes")
        elif fix_first:
            console.print(
                f"[bold yellow]Data volumes KEPT: {fix_first}, then uninstall again. Or "
                "uninstall without --yes to delete them unseen.[/bold yellow]"
            )
            kept.append("data_volumes")
        else:
            kept.append("data_volumes")
            console.print(
                "[dim]Data volumes kept (--yes without --really-delete-data "
                "never deletes data).[/dim]"
            )
    else:
        proceed_to_gate = True
        if foreign:
            console.print(
                "[bold red]Hold on — these stores contain data embeddington "
                "didn't put there:[/bold red]"
            )
            for name in foreign:
                console.print(f"    [red]•[/red] {name}")
            proceed_to_gate = ui.confirm(
                console,
                "I will NOT offer volume deletion unless you acknowledge that the data "
                "above will be destroyed with it. Acknowledge?",
                default=False,
                input_fn=input_fn,
            )
        if proceed_to_gate:
            console.print("  volumes to delete: " + ", ".join(data))
        if proceed_to_gate and ui.typed_confirm(
            console,
            "Delete qdrant_storage + arango_data — the knowledge graph itself? "
            "This cannot be undone.",
            input_fn=input_fn,
        ):
            beside.before_the_first_removal()
            record(data_label, _rm_volumes(run, data))
        else:
            kept.append("data_volumes")

    # 5. state dir — warn when it would strand a kept graph at the guard (EMB-43).
    state_dir = state_paths.resolve_state_dir(env, home)
    if state_dir.exists():
        warning = ""
        if "data_volumes" in kept:
            warning = (
                " [yellow]Careful: you're keeping the graph — deleting its cursor makes "
                "the next install refuse (EMB-43) until you restore the cursor or use "
                "--force-baseline.[/yellow]"
            )

        def rm_state():
            try:
                rmtree(state_dir)
                return True
            except OSError:
                return False

        if keep_way:
            kept.append("state")
        else:
            offer(
                "state",
                f"Remove the state dir {state_dir} (cursor + scratch)?{warning}",
                rm_state,
                default=assume_yes,
            )

    # 6. the clone decision (deletion itself happens after the receipt).
    edits, total = dirty_files(run, repo_root)
    if edits:
        console.print("[yellow]The clone holds this, which may be nowhere else:[/yellow]")
        for name in edits:
            display.say(console, f"    • {name}")
        if total > len(edits):
            console.print(f"    … and {total - len(edits)} more")
    if assume_yes:
        delete_clone = really_delete_data and total == 0 and not keep_way
        if really_delete_data and total:
            console.print(
                "[bold yellow]Clone KEPT: it holds what may be nowhere else, and "
                "unattended mode never deletes unknown data.[/bold yellow]"
            )
    else:
        delete_clone = ui.typed_confirm(
            console,
            f"Delete the clone at {repo_root} (including .venv"
            f"{' and what is listed above' if edits else ''})? This is irreversible.",
            input_fn=input_fn,
        )
    if delete_clone:
        beside.before_the_first_removal()
        on_windows.clone_goes()
    (removed if delete_clone else kept).append("clone")
    if removed:
        on_windows.forget_the_lost_one()

    # 7. receipt — AFTER every decision, including the clone's, and BEFORE the handoff.
    ui.rule(console, "Receipt")
    console.print(f"  Removed: {', '.join(removed) or 'nothing'}")
    if failed:
        console.print(f"  [red]FAILED (still present!): {', '.join(failed)}[/red]")
    console.print(f"  Kept:    {', '.join(kept) or 'nothing'}")
    console.print(
        "\n[bold]Deliberately not touched[/bold] (shared infrastructure — remove "
        "yourself if truly unused):\n"
        "  • Docker / OrbStack / Colima / Homebrew (e.g. `brew uninstall --cask orbstack`)\n"
        "  • Python and pip"
    )
    if platform == "wsl2":
        console.print("  • WSL2 and Linux (more on that at the very end)")
    console.print()
    steps = on_windows.last_lines()
    for line in steps:
        display.say(console, line)
    if found.desktop_steps:
        # Never edited here, unattended or not: Desktop's config holds other servers'
        # entries (and their secrets), so this is the user's own step.
        console.print(
            "[bold]Claude Desktop still has embeddington.[/bold] Uninstall doesn't change "
            "Claude Desktop's settings, so remove it there yourself:"
        )
        for number, step in enumerate(found.desktop_steps, 1):
            console.print(f"  {number}. {step}", markup=False, highlight=False, soft_wrap=True)
        console.print()

    # After everything else, also after what the handover says.
    left = bool(steps or failed or found.unseen)
    about_linux = [display.clean(line) for line in on_windows.system_lines(something_left=left)]
    if delete_clone:
        _self_delete(console, repo_root, mkstemp=mkstemp, execv=execv, farewell=about_linux)
    else:
        console.print(f"[dim]Clone kept at {repo_root}.[/dim]")
        for line in about_linux:
            display.say(console, line)
    return 0


def _production_list_databases(repo_root):
    """Lazy Arango _system databases() using the local root credentials."""

    def list_databases():
        from arango import ArangoClient

        from installer import stack

        password = stack.read_password(repo_root / "consumer" / ".env")
        sys_db = ArangoClient(hosts="http://127.0.0.1:8529").db(
            "_system", username="root", password=password
        )
        return sys_db.databases()

    return list_databases
