"""The made-up data that the demo and the test doubles show (`installer.tui.demo`).

Values only, and two small builders of them (`run_history`, `make_proposal`). Every
`FakeBridge` starts from copies, so a test that changes its answers changes nothing here.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime, timezone

from installer.tui.bridge import Finding, Level, Offered, Preview, Proposal, make_card

# Every canned time is fixed, so snapshots never change with the clock.
DEMO_NOW = datetime(2026, 12, 12, 9, 30, tzinfo=timezone.utc)
GB = 1_000_000_000

FINDINGS = [
    Finding("os", "Operating system", "OK", "macOS 15.2", True, {"platform": "darwin"}),
    Finding("memory", "Memory", "OK", "32 GB", True, {"total": "32 GB"}),
    Finding("disk", "Disk space", "WARN", "38 GB free", None, {"detail": "38 GB free"}),
    Finding(
        "runtime:orbstack",
        "Container runtime",
        "OK",
        "OrbStack, running",
        True,
        {"context": "orbstack", "answered_in": "41 ms", "server": "27.3.1"},
    ),
    Finding(
        "runtime:docker-desktop",
        "Container runtime",
        "NOT RUNNING",
        "Docker Desktop, didn't answer",
        None,
        {"context": "desktop-linux"},
    ),
    Finding(
        "runtime:podman",
        "Container runtime",
        "NOT SUPPORTED",
        "Podman, not supported yet",
        None,
        {},
    ),
    Finding("existing_install", "Existing install", "MISSING", "none yet", None, {}),
    Finding("claude_code", "Claude Code", "OK", "installed", True, {"path": "~/.local/bin"}),
    Finding("claude_desktop", "Claude Desktop", "OK", "installed", True, {}),
    Finding("ports", "Ports", "OK", "6333, 6334, 8529 and 8100 are free", True, {}),
    Finding("git", "git", "OK", "2.47.1", True, {}),
]


def _option(value, label, recommended, reason, evidence=None):
    return {
        "value": value,
        "label": label,
        "recommended": recommended,
        "reason": reason,
        "evidence": evidence or {},
    }


def _question(qid, prompt, options):
    return {"id": qid, "prompt": prompt, "options": options, "default": options[0]["value"]}


PLAN = {
    "schema": 1,
    "kind": "install-plan",
    "findings": [dataclasses.asdict(f) for f in FINDINGS],
    "questions": [
        _question(
            "install_dir",
            "Where should embeddington live?",
            [
                _option(
                    "~/embeddington",
                    "Install into ~/embeddington",
                    True,
                    "a folder of its own",
                    {"writable": "ok: You can write here.", "disk": "warn: 38 GB free."},
                )
            ],
        ),
        _question(
            "runtime",
            "Which container runtime should run the stack?",
            [
                _option(
                    "use",
                    "Use OrbStack",
                    True,
                    "it's running and answered in 41 ms",
                    {"runtime": "OrbStack", "answered_in": "41 ms", "context": "orbstack"},
                ),
                _option("install:colima", "Install Colima", False, "a free runtime from Homebrew"),
                _option("other", "I'll start or install one myself", False, "you stay in charge"),
            ],
        ),
        _question(
            "releases",
            "Which ServiceNow releases should this install hold?",
            [
                _option(
                    "all",
                    "All three: 1.8 GB download, about 7.2 GB on disk",
                    True,
                    "searches can use any of them, and the newest one is followed as it updates",
                    {"releases": "yokohama, zurich, australia"},
                ),
                _option("yokohama", "Yokohama only", False, "frozen since 2026-03-12"),
                _option("zurich", "Zurich only", False, "frozen since 2026-09-10"),
                _option("australia", "Australia only", False, "current"),
            ],
        ),
        _question(
            "claude_code",
            "Connect Claude Code to embeddington?",
            [
                _option(
                    "yes",
                    "Connect Claude Code",
                    True,
                    "Claude Code is installed, and this lets it search your graph",
                ),
                _option("no", "No, skip this", False, "you can connect it later"),
            ],
        ),
        _question(
            "claude_desktop",
            "How should Claude Desktop connect to embeddington?",
            [
                _option(
                    "extension",
                    "One-click extension",
                    True,
                    "Claude Desktop's own install window does the work",
                ),
                _option(
                    "config",
                    "Add it to the config file",
                    False,
                    "adds one entry after showing you the change",
                ),
                _option("no", "No, skip this", False, "you can connect it later"),
            ],
        ),
        _question(
            "updates",
            "Update embeddington every night?",
            [
                _option(
                    "on",
                    "Yes, every night",
                    True,
                    "keeps your graph fresh without you thinking about it",
                ),
                _option(
                    "off",
                    "No, I'll update by hand",
                    False,
                    "nothing runs by itself; turn it on later with: "
                    "embeddington settings set updates.enabled on",
                ),
            ],
        ),
        _question(
            "updates_time",
            "What time should the nightly update run?",
            [
                _option("06:00", "At 06:00", True, "a quiet hour, before you start work"),
                _option(
                    "other",
                    "Another time",
                    False,
                    "pick it later with: embeddington settings set updates.time HH:MM",
                ),
            ],
        ),
        _question(
            "path_entry",
            "Add ~/.local/bin to your PATH so `embeddington` works anywhere?",
            [
                _option(
                    "yes",
                    "Add it to my shell profile",
                    True,
                    "~/.local/bin isn't on your PATH yet; the change is shown to you first",
                ),
                _option("no", "No, skip this", False, "you can run it by its full path instead"),
            ],
        ),
    ],
    "actions": [
        {"id": "install", "label": "Install embeddington and start it", "level": "just-do-it"},
        {"id": "claude_code", "label": "Connect Claude Code", "level": "just-do-it"},
        {"id": "updates", "label": "Update every night at 06:00", "level": "preview-first"},
        {"id": "path_entry", "label": "Add ~/.local/bin to your PATH", "level": "preview-first"},
    ],
    "notes": [],
}

STATUS = {
    "schema": 1,
    "install_path": "~/embeddington",
    "version": "0.4.0",
    "stack": {
        "docker": "running",
        "qdrant": "running",
        "arango": "running",
        "embed": "running",
        "stores_populated": True,
        "network_open": False,
    },
    "updates": {
        "last": "2026-12-12T06:00:41+00:00",
        "tier": "fresh",
        "days": 0,
        "schedule": "every night at 06:00",
    },
    "claude": {
        "code": "registered",
        "code_connected": None,
        "code_settings": "~/.claude.json",
        "desktop": "not wired",
        "mcp_python": "~/embeddington/.venv/bin/python",
        "mcp_python_ok": True,
        "last_connected": "2026-12-12T08:12:03+00:00",
    },
    "fix": [
        "To use the graph from Claude Desktop too, run: embeddington-setup --desktop",
    ],
    "notices": [],
    "releases": {
        "install": "releases",
        "held": ["australia", "yokohama", "zurich"],
        "default": "current",
        "newest": "australia",
        "repeated_failures": [],
        "kept": [],
        "pending_adds": [],
        "emptied": [],
        "incomplete": [],
        "unfinished": None,
        "running": False,
        "advice": [],
    },
}

NEWS = {
    "installed": "v0.4.0",
    "newest": "v0.5.0",
    "waiting": True,
    "notes": [
        "NEW: see what a waiting version brings before you update",
        "FIX: a slow computer no longer loses an install while the graph is merged",
    ],
    "more": 4,
    "reason": None,
    "edits": 0,
}

MiB = 1024 * 1024
METRICS = {
    "schema": 1,
    "kind": "metrics",
    "graph": [
        {
            "release": name,
            "points": points,
            "entities": entities,
            "edges": edges,
            "types": [["Table", entities // 3], ["Field", entities // 4], ["Role", entities // 9]],
            "predicates": [["HAS_FIELD", edges // 2], ["EXTENDS", edges // 5]],
        }
        for name, points, entities, edges in (
            ("australia", 412_880, 96_214, 301_877),
            ("yokohama", 398_102, 91_540, 288_010),
            ("zurich", 405_377, 94_002, 295_416),
        )
    ],
    "services": [
        {
            "name": "qdrant",
            "state": "running",
            "mem_used_bytes": 912 * MiB,
            "mem_limit_bytes": None,
            "cpu_percent": 1.4,
        },
        {
            "name": "arango",
            "state": "running",
            "mem_used_bytes": 1690 * MiB,
            "mem_limit_bytes": 2048 * MiB,
            "cpu_percent": 3.2,
        },
        {
            "name": "embed",
            "state": "running",
            "mem_used_bytes": 640 * MiB,
            "mem_limit_bytes": None,
            "cpu_percent": 0.3,
        },
    ],
    "mem_total_bytes": 16 * 1024 * MiB,
    "volumes": [
        {"name": "embeddington_qdrant_data", "bytes": 3_100_000_000},
        {"name": "embeddington_arango_data", "bytes": 1_900_000_000},
    ],
    "disk_free_bytes": 38 * GB,
    "unavailable": {},
}


def run_history():
    """Twelve runs, newest first: mostly strikes, one gutter, one paused for a person.

    Returns:
        A new list, in the form of `Bridge.history`.
    """
    runs = []
    for i in range(12):
        day = 12 - i
        ok, code, waiting = True, None, False
        if i == 3:
            ok, code = False, "EMB-41"
        if i == 7:
            waiting = True
        runs.append(
            {
                "at": f"2026-12-{day:02d}T06:00:00+00:00",
                "flow": "install" if i == 11 else "update",
                "ok": ok,
                "code": code,
                "seconds": 95.0 + i * 7,
                "actor": "you" if i == 11 else "an unattended run",
                "points": None if not ok else 1_216_359 - i * 4_000,
                "entities": None if not ok else 281_756 - i * 1_500,
                "waiting": waiting,
            }
        )
    return runs


CARDS = [
    {
        **make_card(
            "EMB-41",
            "The graph download stopped part way (ConnectionError).",
            "Check your internet connection, then run: embeddington update",
            fix_command="embeddington update",
            evidence=("embeddington update", 1, "fetching australia: connection reset by peer"),
        ),
        "at": "2026-12-09T06:01:12+00:00",
        "flow": "update",
    }
]

OFFERED = [
    Offered("yokohama", "Yokohama", "frozen", 540_000_000, 2_200_000_000, "2026-03-12"),
    Offered("zurich", "Zurich", "frozen", 610_000_000, 2_400_000_000, "2026-09-10"),
    Offered("australia", "Australia", "current", 650_000_000, 2_600_000_000, None),
]

# What `Bridge.release_state` says about the three held releases: their modes and last updates.
RELEASE_STATE = {
    "install": "releases",
    "default": "current",
    "held": {
        "australia": {
            "mode": "follow-current",
            "last_update": {"at": "2026-12-12T06:00:41+00:00", "outcome": "updated", "applied": 3},
        },
        "yokohama": {
            "mode": "pinned",
            "last_update": {"at": "2026-12-09T06:00:12+00:00", "outcome": "up-to-date"},
        },
        "zurich": {
            "mode": "pinned",
            "last_update": {"at": "2026-12-10T06:00:30+00:00", "outcome": "up-to-date"},
        },
    },
}

LOGS = {
    "qdrant": "== qdrant ==\nqdrant: HTTP listening on 6333\nqdrant: collection ready\n",
    "arango": "== arango ==\narangod: ready for business\n",
    "embed": "== embed ==\nembed: model loaded\nembed: serving on 8100\n",
}

SETTINGS = (
    # key, label, default, level, changeable, help
    ("ui.theme", "Colour theme", "lane-oil", Level.JUST_DO_IT, True, "How the app looks."),
    (
        "updates.enabled",
        "Nightly updates",
        "on",
        Level.PREVIEW_FIRST,
        True,
        "Whether your computer updates embeddington every night (on or off).",
    ),
    (
        "updates.time",
        "Update time",
        "06:00",
        Level.JUST_DO_IT,
        True,
        "When the nightly update runs, as a 24-hour time like 06:00.",
    ),
    (
        "stack.arango_memory_cap",
        "Graph database memory limit",
        "2G",
        Level.PREVIEW_FIRST,
        True,
        "How much memory the graph database may use, like 2G (at least 1G).",
    ),
    (
        "stack.network_access",
        "Let other computers connect",
        "off",
        Level.PREVIEW_FIRST,
        True,
        "Whether other computers on your network can connect to your databases (on or off).",
    ),
    (
        "install.path",
        "Install folder",
        "~/embeddington",
        Level.PREVIEW_FIRST,
        False,
        "Where embeddington is installed. Read-only here.",
    ),
    (
        "state.dir",
        "Data folder",
        "~/.local/share/embeddington",
        Level.PREVIEW_FIRST,
        False,
        "Where embeddington keeps its own files. Read-only here.",
    ),
    (
        "runtime.active",
        "Container app",
        "orbstack",
        Level.PREVIEW_FIRST,
        False,
        "The container app embeddington runs on. Read-only here.",
    ),
)


UNINSTALL_END = "This was the demo: nothing was removed, and nothing is uninstalled."
UNINSTALL_LIST: dict[str, list] = {
    "items": [
        {"label": label, "detail": detail, "kind": kind, "word": word}
        for label, detail, kind, word in (
            (
                "Claude MCP registration (embeddington-local)",
                "1 entry, user scope",
                "safe",
                "recoverable",
            ),
            (
                "the embeddington command and its PATH line",
                "~/.local/bin/embeddington, PATH line in ~/.zshrc",
                "safe",
                "recoverable",
            ),
            (
                "docker containers (qdrant, arango, embed)",
                "stopped & removed, images kept",
                "safe",
                "recoverable",
            ),
            (
                "embed_models volume (bge-m3 model cache)",
                "~2 GB (estimate), re-downloads on reinstall",
                "safe",
                "recoverable",
            ),
            (
                "qdrant_storage + arango_data volumes (THE knowledge graph)",
                "re-import costs ~1 GB",
                "data",
                "irreversible",
            ),
            ("state dir ~/.local/share/embeddington", "148K", "safe", "recoverable"),
            (
                "MCP server deps (inside the clone's .venv)",
                "removed with the clone",
                "info",
                "info",
            ),
            (
                "embeddington in Claude Desktop",
                "remove it in Claude Desktop yourself; steps at the end",
                "info",
                "info",
            ),
            ("the clone at ~/embeddington", "412M", "data", "irreversible"),
        )
    ],
    "unseen": [],
}


def make_proposal(pid, kind, title, *, why="", params=None):
    """A waiting change with a made-up preview, the same one for every kind.

    Args:
        pid: Its id.
        kind: Its kind, such as ``updates-schedule``.
        title: Its preview's title.
        why: Why it was proposed.
        params: Its parameters; ``{"value": "on"}`` when None.

    Returns:
        The proposal.
    """
    preview = Preview(
        title=title,
        before=["embeddington has no nightly update on this Mac."],
        after=["macOS updates embeddington every night at 06:00, or when the Mac wakes."],
        steps=[
            "Write ~/Library/LaunchAgents/com.github.whiffernet.embeddington.update.plist.",
            "Load it, so that it runs from tonight.",
        ],
        backup=None,
        undo="embeddington settings set updates.enabled off",
    )
    return Proposal(
        id=pid,
        kind=kind,
        params=params or {"value": "on"},
        proposed_by="an unattended run",
        proposed_at="2026-12-12T09:10:00+00:00",
        why=why,
        preview=preview.to_dict(),
        fingerprint="demo",
    )


# ---- what the demo's runs end with -------------------------------------------------

CHECK_DOC = {
    "schema": 1,
    "healthy": True,
    "preflight": [
        {"name": "Python", "ok": True, "detail": "3.12"},
        {"name": "Container runtime", "ok": True, "detail": "answering"},
    ],
    "rows": [
        {"name": "Local stack", "ok": True, "detail": "qdrant, arango and embed are running"},
        {"name": "Claude Code", "ok": True, "detail": "registered"},
        {"name": "Updates", "ok": True, "detail": "every night at 06:00"},
    ],
}


INSTALLED = "embeddington is installed and running."
REPAIRED = "Repaired embeddington: every part was re-checked."
