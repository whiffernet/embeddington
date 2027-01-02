"""The app on canned data (`installer.tui.demo_data`): no network, no runtime, nothing written.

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
from installer.tui.demo_data import (
    CARDS,
    CHECK_DOC,
    DEMO_NOW,
    FINDINGS,
    INSTALLED,
    LOGS,
    METRICS,
    NEWS,
    OFFERED,
    PLAN,
    RELEASE_STATE,
    REPAIRED,
    SETTINGS,
    STATUS,
    UNINSTALL_END,
    UNINSTALL_LIST,
    make_proposal,
    run_history,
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
        on_wsl2_value: What `on_wsl2` answers.
        background_data: What `background_run` answers (None: no run is going).
        front_data: What `run_in_front` answers (None: no run is going).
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
        self.setting_values = {key: default for key, _l, default, *_ in SETTINGS}
        self.setting_values.update(setting_values or {})
        self.setting_sources: dict[str, str] = {key: "default" for key in self.setting_values}
        self.setting_evidence: dict[str, str | None] = {
            "state.dir": "the default location",
            "runtime.active": "default, answered in 41 ms",
        }
        self.setting_sources.update({key: "detected" for key in self.setting_evidence})
        self.proposals: list[Proposal] = [
            make_proposal(
                "updates-schedule-3f9a1c",
                "updates-schedule",
                "Turn on nightly updates at 06:00",
                why="an unattended run set updates.enabled",
            )
        ]
        self.approval_result = "This is the demo: nothing was changed."
        self.installed_value = installed
        self.on_wsl2_value = False
        self.background_data: dict | None = None
        self.front_data: str | None = None
        self.retires_on_value: str | None = None
        self.findings_data = list(FINDINGS)
        self.plan_data = copy.deepcopy(PLAN)
        self.status_data = copy.deepcopy(STATUS)
        self.metrics_data = copy.deepcopy(METRICS)
        self.history_data = run_history()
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

    def end_reads(self, *, now: bool = False) -> None:
        """Nothing to do: the demo starts no program."""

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
        proposal = make_proposal(pid, kind, title, params=params)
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
            for key, label, _default, level, changeable, help_text in SETTINGS
        ]

    def set_setting(self, key: str, raw: str) -> SetOutcome:
        """Save a just-do-it setting; queue a preview-first one as a new proposal.

        Like the engine, one that is already so is saved at once: there is nothing to preview.
        """
        self._call("set_setting", key, raw)
        level = next(spec[3] for spec in SETTINGS if spec[0] == key)
        if level is Level.JUST_DO_IT or raw == self.setting_values[key]:
            self.setting_values[key] = raw
            self.setting_sources[key] = "you"
            return SetOutcome(key, raw, Route.APPLY, None)
        self._next_id += 1
        pid = f"setting-{self._next_id:06x}"
        self.proposals.append(
            make_proposal(
                pid, "setting", f"Set {key} to {raw}", params={key: raw}, why=f"set {key}"
            )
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

    def background_run(self) -> dict | None:
        """The run going in the background: none, unless a test says so."""
        self._call("background_run")
        return copy.deepcopy(self.background_data)

    def run_in_front(self) -> str | None:
        """The run going in a terminal: none, unless a test says so."""
        self._call("run_in_front")
        return self.front_data

    def on_wsl2(self) -> bool:
        """Whether the demo plays a PC with WSL2."""
        self._call("on_wsl2")
        return self.on_wsl2_value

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
