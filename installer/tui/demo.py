"""The app on canned data: no network, no container runtime, nothing written.

`FakeBridge` answers every bridge call from fixed data covering every tab: findings, a
plan, status, metrics for three releases, twelve runs of history, a waiting version, one error
card, one pending change and three offered releases. It records each call in ``calls`` and can be
told to fail any method (``fail={"metrics": "EMB-21"}``). `FakeFlowRunner` plays scripted
child runs: lines, step events, pauses, a block that waits for `FakeFlowRunner.release`,
and a final `FlowResult`. Tests, snapshots and the docs' demo use them; later screens add
the canned data and recording they need (ruling R3).

Run the app on them: ``python -m installer.tui.demo [--theme NAME] [--start install|control]``.
Choosing to uninstall ends the demo with a sentence and nothing else.
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import dataclasses
import tempfile
from collections.abc import Callable, Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from installer.tui.bridge import (
    INSTALL_STEPS,
    THEME_NAMES,
    UPDATE_STEPS,
    BridgeError,
    Finding,
    Level,
    Offered,
    PathCheck,
    PreparedApproval,
    Preview,
    Proposal,
    Route,
    SetOutcome,
    SettingView,
    make_card,
)
from installer.tui.flows import BUSY, FlowResult

__all__ = [
    "INSTALL_STEPS",
    "UPDATE_STEPS",
    "FakeBridge",
    "FakeFlowRunner",
    "block",
    "build_app",
    "line",
    "main",
    "result",
    "sleep",
    "step",
]

# Every canned time is fixed, so snapshots never change with the clock.
DEMO_NOW = datetime(2026, 12, 12, 9, 30, tzinfo=timezone.utc)
GB = 1_000_000_000

# ---- canned data ------------------------------------------------------------------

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


def _history():
    """Twelve runs, newest first: mostly strikes, one gutter, one paused for a person."""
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

_SETTINGS = (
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


def _proposal(pid, kind, title, *, why="", params=None):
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


# ---- the bridge double --------------------------------------------------------------


class FakeBridge:
    """Canned answers for every `installer.tui.bridge.Bridge` method, and a call record.

    Attributes:
        calls: ``(method, args)`` for every call, in order.
        fail: Method name -> what it raises: an EMB code, a card dict or a BridgeError.
        setting_values: The current value of each setting.
        proposals: Every proposal, resolved ones included.
        approval_result: What an approved change says it did.
        installed_value: What `installed` answers.
        retires_on_value: What `retires_on` answers (None: the feed has no end date).
        findings_data, plan_data, status_data, metrics_data, history_data, cards_data,
        offered_data, logs_data, uninstall_data: The canned answers (tests may replace
            them).
        dir_checks: Path as typed -> its checks; unlisted paths get `ok_checks`.
        scripted: Method name -> outcomes still to play, one per call (see `queue`).
        setting_evidence: Setting key -> the note that explains a detected value.
    """

    def __init__(
        self,
        *,
        setting_values: dict[str, str] | None = None,
        fail: dict[str, Any] | None = None,
        installed: bool = True,
    ):
        """Build the double with the canned data.

        Args:
            setting_values: Settings to override, such as ``{"ui.theme": "phosphor"}``.
            fail: Method name -> what it raises (see the class attributes).
            installed: What `installed` answers.
        """
        self.calls: list[tuple[str, tuple]] = []
        self.clipboard_works = True  # what the engine's clipboard tools report for bundle()
        self.fail: dict[str, Any] = dict(fail or {})
        self.setting_values = {key: default for key, _l, default, *_ in _SETTINGS}
        self.setting_values.update(setting_values or {})
        self.setting_sources: dict[str, str] = {key: "default" for key in self.setting_values}
        self.setting_evidence: dict[str, str | None] = {
            "state.dir": "the default location",
            "runtime.active": "default, answered in 41 ms",
        }
        self.setting_sources.update({key: "detected" for key in self.setting_evidence})
        self.proposals: list[Proposal] = [
            _proposal(
                "updates-schedule-3f9a1c",
                "updates-schedule",
                "Turn on nightly updates at 06:00",
                why="an unattended run set updates.enabled",
            )
        ]
        self.approval_result = "This is the demo: nothing was changed."
        self.installed_value = installed
        self.retires_on_value: str | None = None
        self.findings_data = list(FINDINGS)
        self.plan_data = copy.deepcopy(PLAN)
        self.status_data = copy.deepcopy(STATUS)
        self.metrics_data = copy.deepcopy(METRICS)
        self.history_data = _history()
        self.news_data = copy.deepcopy(NEWS)
        self.cards_data = copy.deepcopy(CARDS)
        self.offered_data = list(OFFERED)
        self.release_state_data: dict = copy.deepcopy(RELEASE_STATE)
        self.logs_data = dict(LOGS)
        self.uninstall_data: dict = copy.deepcopy(UNINSTALL_LIST)
        self.dir_checks: dict[str, list[PathCheck]] = {}
        self.ok_checks = [
            PathCheck("writable", "ok", "You can write here."),
            PathCheck("disk", "ok", "38 GB free, enough for every release."),
        ]
        self.scripted: dict[str, list[Any]] = {}
        self._next_id = 0

    def new_round(self) -> None:
        """Nothing to do: every call is answered from the canned data."""

    def add_proposal(
        self, pid: str, kind: str, title: str, *, params: dict | None = None
    ) -> Proposal:
        """Add one more waiting proposal, as a run that paused for a person would.

        Args:
            pid: Its id.
            kind: Its kind, such as ``runtime-install``.
            title: Its preview's title.
            params: Its parameters.

        Returns:
            The new proposal.
        """
        proposal = _proposal(pid, kind, title, params=params)
        self.proposals.append(proposal)
        return proposal

    def queue(self, method: str, *outcomes: Any) -> FakeBridge:
        """Script the next calls of ``method``, one outcome per call, in order.

        An outcome is an EMB code, a card dict or a `BridgeError` (the call raises it), a
        `Preview` or `PreparedApproval` (`prepare` returns it), or None (the call behaves
        as usual). Once the queue is empty calls behave as usual again. A persistent
        failure in ``fail`` still applies after that.

        Args:
            method: The bridge method's name.
            *outcomes: What each coming call does.

        Returns:
            The bridge, so calls chain.
        """
        self.scripted.setdefault(method, []).extend(outcomes)
        return self

    def _call(self, name: str, *args) -> Any:
        """Record the call, raise a scripted or persistent failure, else return the outcome."""
        self.calls.append((name, args))
        queued = self.scripted.get(name)
        outcome = queued.pop(0) if queued else None
        failure = self.fail.get(name) if outcome is None else outcome
        if failure is None or not isinstance(failure, str | dict | BridgeError):
            return outcome
        if isinstance(failure, BridgeError):
            raise failure
        if isinstance(failure, dict):
            raise BridgeError(failure)
        raise BridgeError(
            make_card(
                failure,
                f"The demo was told to fail {name}.",
                "Nothing to fix: this failure is part of the demo.",
            )
        )

    def findings(self) -> list[Finding]:
        """Canned findings."""
        self._call("findings")
        return list(self.findings_data)

    def plan(self) -> dict:
        """The canned install plan."""
        self._call("plan")
        return copy.deepcopy(self.plan_data)

    def check_dir(self, path: str) -> list[PathCheck]:
        """Canned folder checks: ``dir_checks[path]``, else all ok."""
        self._call("check_dir", path)
        return list(self.dir_checks.get(path, self.ok_checks))

    def status(self) -> dict:
        """The canned status document."""
        self._call("status")
        return copy.deepcopy(self.status_data)

    def metrics(self) -> dict:
        """The canned metrics document."""
        self._call("metrics")
        return copy.deepcopy(self.metrics_data)

    def history(self, limit: int = 30) -> list[dict]:
        """The canned runs, newest first."""
        self._call("history", limit)
        return copy.deepcopy(self.history_data[:limit])

    def news(self) -> dict:
        """The canned waiting version."""
        self._call("news")
        return copy.deepcopy(self.news_data)

    def settings(self) -> list[SettingView]:
        """The settings with their current values."""
        self._call("settings")
        return [
            SettingView(
                key,
                label,
                self.setting_values[key],
                self.setting_sources[key],
                self.setting_evidence.get(key),
                level,
                changeable,
                help_text,
            )
            for key, label, _default, level, changeable, help_text in _SETTINGS
        ]

    def set_setting(self, key: str, raw: str) -> SetOutcome:
        """Save a just-do-it setting; queue a preview-first one as a new proposal.

        Like the engine, one that is already so is saved at once: there is nothing to preview.
        """
        self._call("set_setting", key, raw)
        level = next(spec[3] for spec in _SETTINGS if spec[0] == key)
        if level is Level.JUST_DO_IT or raw == self.setting_values[key]:
            self.setting_values[key] = raw
            self.setting_sources[key] = "you"
            return SetOutcome(key, raw, Route.APPLY, None)
        self._next_id += 1
        pid = f"setting-{self._next_id:06x}"
        self.proposals.append(
            _proposal(pid, "setting", f"Set {key} to {raw}", params={key: raw}, why=f"set {key}")
        )
        return SetOutcome(key, raw, Route.QUEUE, pid)

    def pending(self, include_resolved: bool = False) -> list[Proposal]:
        """The proposals, waiting ones only unless ``include_resolved``."""
        self._call("pending", include_resolved)
        return [
            dataclasses.replace(p)
            for p in self.proposals
            if include_resolved or p.status == "pending"
        ]

    def _waiting(self, pid: str) -> Proposal:
        for p in self.proposals:
            if p.id == pid and p.status == "pending":
                return p
        raise BridgeError(
            make_card(
                "EMB-81",
                f"Nothing called {pid} is waiting.",
                "See what is waiting with: embeddington pending",
                fix_command="embeddington pending",
            )
        )

    def prepare(self, id: str) -> PreparedApproval:
        """The review of a waiting proposal."""
        outcome = self._call("prepare", id)
        proposal = self._waiting(id)
        if isinstance(outcome, PreparedApproval):
            return outcome
        preview = outcome if isinstance(outcome, Preview) else Preview(**proposal.preview)
        return PreparedApproval(dataclasses.replace(proposal), preview, "demo", DEMO_NOW)

    def approve(
        self, prepared: PreparedApproval, *, on_line: Callable[[str], None] | None = None
    ) -> Proposal:
        """Mark the proposal applied, saying each step on ``on_line``."""
        self._call("approve", prepared.proposal.id)
        proposal = self._waiting(prepared.proposal.id)
        for text in prepared.preview.steps:
            if on_line is not None:
                on_line(text)
        proposal.status, proposal.resolved_at, proposal.result = (
            "applied",
            DEMO_NOW.isoformat(),
            self.approval_result,
        )
        return dataclasses.replace(proposal)

    def reject(self, id: str) -> Proposal:
        """Mark the proposal rejected."""
        self._call("reject", id)
        proposal = self._waiting(id)
        proposal.status, proposal.resolved_at = "rejected", DEMO_NOW.isoformat()
        return dataclasses.replace(proposal)

    def cards(self, limit: int = 20) -> list[dict]:
        """The canned error cards, newest first."""
        self._call("cards", limit)
        return copy.deepcopy(self.cards_data[:limit])

    def bundle(self) -> tuple[Path, str, bool]:
        """A bundle's path, text and whether the clipboard took it; nothing is written.

        ``clipboard_works`` (default True) stands in for the engine's clipboard tools.
        """
        self._call("bundle")
        path = Path("~/.local/share/embeddington/bundles/embeddington-debug-demo.md")
        text = "# embeddington debug bundle\n\nThis is the demo: nothing was collected.\n"
        return path, text, self.clipboard_works

    def logs(self, service: str | None, lines: int) -> tuple[str, bool]:
        """Canned log lines for one service, or all three."""
        self._call("logs", service, lines)
        names = list(self.logs_data) if service is None else [service]
        return "\n".join(self.logs_data.get(n, f"== {n} ==\n(no logs)\n") for n in names), True

    def offered_releases(self) -> list[Offered]:
        """The three canned offered releases."""
        self._call("offered_releases")
        return list(self.offered_data)

    def release_state(self) -> dict:
        """The canned release record: install kind, default, modes and last updates."""
        self._call("release_state")
        return copy.deepcopy(self.release_state_data)

    def retires_on(self) -> str | None:
        """The canned end date of a single-release feed (None unless a test sets one)."""
        self._call("retires_on")
        return self.retires_on_value

    def uninstall_list(self) -> dict:
        """What an uninstall would list on the demo's made-up Mac."""
        self._call("uninstall_list")
        return copy.deepcopy(self.uninstall_data)

    def installed(self) -> bool:
        """Whether this clone counts as installed."""
        self._call("installed")
        return self.installed_value


# ---- the flow runner double --------------------------------------------------------


def line(text: str) -> tuple[str, Any]:
    """A script event: one stderr line."""
    return ("line", text)


def step(name: str, state: str, detail: str | None = None) -> tuple[str, Any]:
    """A script event: one progress event."""
    return ("step", {"step": name, "state": state, "detail": detail, "at": DEMO_NOW.isoformat()})


def sleep(seconds: float) -> tuple[str, Any]:
    """A script event: a pause (cut short by `FakeFlowRunner.stop`)."""
    return ("sleep", seconds)


def block() -> tuple[str, Any]:
    """A script event: wait until `FakeFlowRunner.release` (or `stop`)."""
    return ("block", None)


def result(exit_code: int, doc: dict | None = None) -> tuple[str, Any]:
    """A script event: end the run with this `FlowResult`."""
    return ("result", FlowResult(exit_code, doc))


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


def _default_script(args: list[str], delay: float) -> list[tuple[str, Any]]:
    """A run that walks every step to done and succeeds."""
    verb = args[0] if args else ""
    if verb == "check":
        return [result(0, CHECK_DOC)]
    names = UPDATE_STEPS if verb == "update" else INSTALL_STEPS
    events: list[tuple[str, Any]] = []
    for name in names:
        events += [step(name, "start"), line(f"{name}: working"), sleep(delay)]
        events += [step(name, "done")]
    doc = {
        "schema": 1,
        "kind": f"{verb}-result" if verb else "result",
        "ok": True,
        "exit_code": 0,
        "receipt": [REPAIRED if "mode=repair" in args else INSTALLED, "Claude Code is connected."],
        "pending": [],
        "errors": [],
    }
    return events + [result(0, doc)]


def _release_script(args: list[str], bridge: FakeBridge | None) -> list[tuple[str, Any]]:
    """What ``embeddington releases ... --json`` would answer on the demo's made-up install.

    A ``--dry-run`` previews; add, drop and migrate with ``--yes`` queue a change in the
    bridge (exit 3, its id in ``proposal_id``); default and pin just happen (exit 0) and
    change what the bridge reports.

    Args:
        args: The child's arguments, ``["releases", action, ...]``.
        bridge: The demo's bridge, to queue changes in and change; None only previews.

    Returns:
        The script of one run.
    """
    action = args[1] if len(args) > 1 else "list"
    name = args[2] if len(args) > 2 and not args[2].startswith("-") else None
    doc: dict[str, Any] = {
        "schema": 1,
        "kind": "release-change",
        "action": action,
        "change": f"release-{action}",
        "params": {"release": name} if name else {},
        "route": None,
        "status": None,
        "proposal_id": None,
        "preview": None,
        "result": None,
        "warnings": [],
    }
    if "--dry-run" in args:
        title = f"{action.capitalize()} release {name}"
        preview = Preview(title, [f"{name} is held."], [f"{name} is gone."], [], None, "an add")
        doc.update(route="dry-run", status="previewed", preview=preview.to_dict())
        return [sleep(0.2), result(0, doc)]
    if action in ("add", "drop", "migrate") and bridge is not None:
        pid = f"release-{action}-{len(bridge.proposals) + 1:04d}"
        title = f"{action.capitalize()} release {name}" if name else "Migrate this install"
        bridge.add_proposal(pid, f"release-{action}", title, params={"release": name})
        doc.update(route="queue", status="pending", proposal_id=pid)
        return [sleep(0.2), result(3, doc)]
    if action == "default" and bridge is not None and name:
        bridge.status_data["releases"]["default"] = name
        doc["result"] = f"Searches now default to {name}."
    elif action == "pin" and bridge is not None and name:
        off = "--off" in args
        held = (bridge.release_state_data or {}).get("held", {})
        if name in held:
            held[name]["mode"] = "follow-current" if off else "pinned"
        doc["result"] = f"{name} follows the current release." if off else f"{name} is pinned."
    doc.update(route="apply", status="applied")
    return [sleep(0.2), result(0, doc)]


class FakeFlowRunner:
    """Plays scripted child runs in place of `installer.tui.flows.FlowRunner`.

    Each `run` plays the next script given (or, when none is left, a default run that
    walks every step to done). A script is a list of events made with `line`, `step`,
    `sleep`, `block` and `result`.

    Attributes:
        scripts: The scripts still to play, in order.
        runs: The ``args`` of each run, in order.
        stops: How many times `stop` was called while a run was going.
        running: True while a run is playing.
        blocked: True while a run waits at a `block` event.
        delay: Seconds each step takes in the default script.
        state_dir: Where the install screen writes its answers file (a temporary folder
            of the runner's own unless one is given).
    """

    def __init__(
        self,
        scripts: Iterable[list] | None = None,
        *,
        delay: float = 0.0,
        state_dir: Path | None = None,
        bridge: FakeBridge | None = None,
    ):
        """Queue the scripts.

        Args:
            scripts: Scripts for the runs to come, in order.
            delay: Seconds each step takes in the default script (the demo uses a few
                tenths, so the scoreboard can be watched).
            state_dir: Where the install screen writes its answers file; by default a
                temporary folder of this runner's own, made when first asked for and
                removed with the runner. Never the real state folder.
            bridge: The demo's bridge: ``releases`` runs with no script queue a change in it
                and change what it reports, as the real child would on the real install.
        """
        self.bridge = bridge
        self._state_dir = Path(state_dir) if state_dir is not None else None
        self._scratch: tempfile.TemporaryDirectory | None = None
        self.scripts: list[list] = [list(s) for s in scripts or []]
        self.runs: list[list[str]] = []
        self.stops = 0
        self.running = False
        self.blocked = False
        self.delay = delay
        self._released = False
        self._gate: asyncio.Event | None = None
        self._stop: asyncio.Event | None = None

    @property
    def state_dir(self) -> Path:
        """The folder answers files go in (as `FlowRunner.state_dir`)."""
        if self._state_dir is None:
            self._scratch = tempfile.TemporaryDirectory(prefix="embeddington-demo-")
            self._state_dir = Path(self._scratch.name)
        return self._state_dir

    def script(self, *events: tuple[str, Any]) -> FakeFlowRunner:
        """Queue one more script.

        Args:
            *events: The script's events.

        Returns:
            This runner, so calls chain.
        """
        self.scripts.append(list(events))
        return self

    def release(self) -> None:
        """Let a run waiting at a `block` event carry on (or the next block pass)."""
        self._released = True
        if self._gate is not None:
            self._gate.set()

    async def _wait(self, awaitable) -> bool:
        """Wait for ``awaitable`` unless stopped first; True when it finished."""
        assert self._stop is not None
        waiter = asyncio.ensure_future(awaitable)
        stopper = asyncio.ensure_future(self._stop.wait())
        done, _ = await asyncio.wait({waiter, stopper}, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        stopper.cancel()
        return waiter in done and not self._stop.is_set()

    async def run(
        self,
        args: list[str],
        *,
        on_line: Callable[[str], None],
        on_step: Callable[[dict], None],
    ) -> FlowResult:
        """Play the next script.

        Args:
            args: The flow's arguments (recorded in `runs`).
            on_line: Called for each ``line`` event.
            on_step: Called for each ``step`` event.

        Returns:
            The script's `FlowResult`; ``FlowResult(-15, None)`` when stopped, and
            ``FlowResult(0, None)`` for a script with no ``result`` event.

        Raises:
            RuntimeError: Another run is playing; it goes on (as `FlowRunner.run`).
        """
        if self.running:
            raise RuntimeError(BUSY)
        self.runs.append(list(args))
        if self.scripts:
            events = self.scripts.pop(0)
        elif args[:1] == ["releases"]:
            events = _release_script(args, self.bridge)
        else:
            events = _default_script(args, self.delay)
        self._stop = asyncio.Event()
        self.running = True
        try:
            for kind, payload in events:
                await asyncio.sleep(0)  # let the app draw between events
                if self._stop.is_set():
                    return FlowResult(-15, None)
                if kind == "line":
                    on_line(payload)
                elif kind == "step":
                    on_step(dict(payload))
                elif kind == "sleep":
                    if not await self._wait(asyncio.sleep(payload)):
                        return FlowResult(-15, None)
                elif kind == "block":
                    if self._released:
                        self._released = False
                        continue
                    self._gate = asyncio.Event()
                    self.blocked = True
                    try:
                        if not await self._wait(self._gate.wait()):
                            return FlowResult(-15, None)
                    finally:
                        self.blocked = False
                        self._released = False
                        self._gate = None
                elif kind == "result":
                    return payload
                else:
                    raise ValueError(f"unknown script event {kind!r}")
            return FlowResult(0, None)
        finally:
            self.running = False

    async def stop(self) -> None:
        """Stop the run that is playing, as SIGTERM would; nothing when none is."""
        if not self.running or self._stop is None:
            return
        self.stops += 1
        self._stop.set()


# ---- running the demo ---------------------------------------------------------------


def build_app(argv: list[str] | None = None):
    """The app on the doubles, as ``python -m installer.tui.demo`` runs it.

    Args:
        argv: ``[--theme NAME] [--start install|control]``.

    Returns:
        An `installer.tui.app.EmbeddingtonApp`.
    """
    from installer.tui.app import EmbeddingtonApp

    parser = argparse.ArgumentParser(
        prog="python -m installer.tui.demo",
        description="See the embeddington app on made-up data. Nothing is installed or changed.",
    )
    parser.add_argument("--theme", choices=THEME_NAMES, default=None)
    parser.add_argument("--start", choices=("install", "control"), default="control")
    args = parser.parse_args(argv)
    values = {"ui.theme": args.theme} if args.theme else None
    bridge = FakeBridge(setting_values=values, installed=args.start == "control")
    # One offered release the demo install doesn't hold, so the Releases tab has something to add.
    bridge.offered_data.append(
        Offered("brazil", "Brazil", "updated", 580_000_000, 2_300_000_000, None)
    )
    flows = FakeFlowRunner(delay=0.4, bridge=bridge)
    return EmbeddingtonApp(bridge, flows, start=args.start, parting=UNINSTALL_END)


def main(argv: list[str] | None = None) -> int:
    """Run the demo app.

    Args:
        argv: The demo's arguments (default: the command line).

    Returns:
        The exit code.
    """
    build_app(argv).run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
