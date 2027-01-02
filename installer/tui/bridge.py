"""The one door between the terminal app and the installer engine.

Screens never import the engine. They call a `Bridge` from a thread worker, and they get
the engine's names (dataclasses, step lists, the text cleaners) from the re-exports here
(ruling R2). Every bridge method turns a failure into a `BridgeError` carrying the error
card a person reads: a `SetupError` keeps its code, anything else becomes EMB-99 naming
only the exception's type. Screens catch `BridgeError` and nothing else.

What only reads runs on `Bridge._reads`, whose programs end when the app does (`end_reads`). What
changes something runs on `Bridge.ctx`: it has its own rules for stopping, or isn't stopped.

Writes that could otherwise reach the terminal run on `quiet_context`: no streamed child
output, no console, and any prompt raises, because the app has already shown the person
what will happen and taken their yes.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import dataclasses
import functools
import io
import threading
from collections.abc import Callable
from concurrent.futures import Future
from pathlib import Path
from typing import Any

from rich.console import Console

from consumer.releases import state as release_state_mod
from consumer.releases.sizes import human_size
from installer import (
    background,
    disk_room,
    import_step,
    install_record,
    release_choice,
    uninstall,
    windows_side,
)
from installer.claude_step import USER_SCOPE_NAME
from installer.cron import normalize_time
from installer.engine import (
    bundle,
    cards,
    code_news,
    findings,
    history,
    metrics,
    paths,
    pending,
    plan,
    reading,
    release_cards,
    release_verbs,
    settings,
)
from installer.engine.changes import Preview
from installer.engine.code_news import told
from installer.engine.context import EngineContext
from installer.engine.display import clean, copyable, one_line
from installer.engine.edits_change import KIND as EDITS_ASIDE
from installer.engine.files import write_private
from installer.engine.findings import Finding
from installer.engine.levels import Level, Route
from installer.engine.paths import PathCheck
from installer.engine.pending import PreparedApproval, Proposal
from installer.engine.progress import INSTALL_STEPS, STATES, UPDATE_STEPS
from installer.engine.settings import SetOutcome, SettingView
from installer.errors import Evidence, SetupError, repair_helps
from installer.release_choice import Offered, status_words
from installer.status import code_line
from installer.waiting import elapsed_text
from installer.windows_claude import described as claude_on_windows

THEME_NAMES = settings.THEMES

__all__ = [
    "EDITS_ASIDE",
    "INSTALL_STEPS",
    "STATES",
    "THEME_NAMES",
    "UPDATE_STEPS",
    "USER_SCOPE_NAME",
    "Bridge",
    "BridgeError",
    "Finding",
    "Level",
    "LineSink",
    "Offered",
    "PathCheck",
    "PreparedApproval",
    "Preview",
    "Proposal",
    "Route",
    "SetOutcome",
    "SettingView",
    "claude_on_windows",
    "clean",
    "code_line",
    "copyable",
    "elapsed_text",
    "human_size",
    "make_card",
    "normalize_time",
    "one_line",
    "quiet_context",
    "repair_helps",
    "status_words",
    "told",
    "write_private",
]


class BridgeError(Exception):
    """An engine call failed; ``card`` is what to show in place of its data.

    Attributes:
        card: The error card: ``code``, ``summary``, ``fix``, ``fix_command``,
            ``repair``, ``evidence`` and ``anchor`` (see `installer.engine.cards.card`).
    """

    def __init__(self, card: dict):
        super().__init__(f"{card.get('code')}: {card.get('summary')}")
        self.card = card


class LineSink(io.TextIOBase):
    """A text file that hands each complete line written to it to a callback.

    Rich writes a console's output here, so engine messages reach the app's log one line
    at a time instead of the terminal the app is drawing on. A last line without a newline is
    passed on by `close`, so whoever made the sink closes it once nothing writes any more.
    """

    def __init__(self, on_line: Callable[[str], None]):
        super().__init__()
        self._on_line = on_line
        self._partial = ""

    def write(self, text: str) -> int:
        """Buffer ``text`` and pass on every line it completes.

        Args:
            text: Text written by the console.

        Returns:
            The number of characters taken.
        """
        self._partial += text
        *done, self._partial = self._partial.split("\n")
        for line in done:
            self._on_line(line)
        return len(text)

    def close(self) -> None:
        """Pass on what was written after the last newline, if anything, then close.

        Closing again does nothing.
        """
        rest, self._partial = self._partial, ""
        try:
            if rest:
                self._on_line(rest)
        finally:
            super().close()

    def writable(self) -> bool:
        """Always true: this is an output stream."""
        return True

    def isatty(self) -> bool:
        """Never a terminal, so Rich writes plain text."""
        return False


def _refuse(prompt: str = "") -> str:
    """The quiet context's input: the app already showed the change, so nothing may ask."""
    raise RuntimeError("the app already reviewed this change; nothing may prompt here")


def _drop(_line: str) -> None:
    """An ``on_line`` that discards the line."""


def quiet_context(ctx: EngineContext, on_line: Callable[[str], None]) -> EngineContext:
    """``ctx`` made safe to run while the app owns the terminal.

    Every command runs with ``stream=False``. What a command would have streamed to the
    terminal (its stdout and stderr) is passed to ``on_line`` a line at a time; the output
    of a command the engine captures to read itself is not, because it can be config text
    with values in it. The console writes to ``on_line`` as plain text. The context is
    interactive (the person approved in the app) and any prompt raises.

    Args:
        ctx: The EngineContext.
        on_line: Called with each line of output, without its newline.

    Returns:
        A new EngineContext.
    """
    base_run = ctx.run

    def run(cmd, **kwargs):
        streamed = bool(kwargs.get("stream"))
        kwargs["stream"] = False
        result = base_run(cmd, **kwargs)
        if streamed:
            for text in (getattr(result, "out", ""), getattr(result, "err", "")):
                for line in (text or "").splitlines():
                    on_line(line)
        return result

    console = Console(file=LineSink(on_line), width=100, color_system=None, force_terminal=False)
    return dataclasses.replace(ctx, run=run, console=console, interactive=True, input_fn=_refuse)


def make_card(
    code: str,
    summary: str,
    fix: str,
    *,
    fix_command: str | None = None,
    evidence: tuple[str, int | None, str] | None = None,
) -> dict:
    """An error card built the engine's way, for the demo and the test doubles.

    Args:
        code: The EMB code.
        summary: What went wrong, in plain words.
        fix: What to do about it.
        fix_command: A command that fixes it, if there is one.
        evidence: ``(command, exit_code, output_tail)``, or None.

    Returns:
        The card, with the same keys `BridgeError.card` has.
    """
    ev = Evidence(*evidence) if evidence is not None else None
    return cards.card(SetupError(code, summary, fix, fix_command=fix_command, evidence=ev))


def _guarded(method: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap a bridge method so every failure leaves it as a `BridgeError`."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except BridgeError:
            raise
        except reading.Left:
            # The app is closing. Textual lets a cancelled worker go without a word.
            raise asyncio.CancelledError from None
        except SetupError as err:
            raise BridgeError(cards.card(err)) from err
        except Exception as exc:  # noqa: BLE001 - every failure becomes a card on screen
            known = reading.ran_out(exc) or cards.unexpected_error(exc)
            raise BridgeError(cards.card(known)) from exc

    return wrapper


class _Round:
    """What the tabs ask for in one round of refreshing: each thing is read once, for all.

    A read belongs to the round it began in. The next round is another object, so whoever
    asks there never gets an answer from before it, and this one goes when its last caller
    has been answered.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reads: dict[str, Future] = {}

    def answer(self, name: str, read: Callable[[], Any]) -> Any:
        """The answer to ``name``: read now if nobody has asked yet, else the same one.

        Args:
            name: What is asked for.
            read: Reads it. Called by the first caller only, in that caller's thread.

        Returns:
            A copy of the answer that is the caller's own.

        Raises:
            BridgeError: The read failed. Every caller gets one of its own, with the same card.
        """
        mine: Future = Future()
        with self._lock:  # held to see who is first, never while reading
            shared = self._reads.setdefault(name, mine)
        if shared is mine:
            try:
                mine.set_result(read())
            except BaseException as exc:  # noqa: BLE001 - whatever it is, the others must not hang
                mine.set_exception(exc)
        failure = shared.exception()  # waits until the read has ended
        if isinstance(failure, BridgeError):
            raise BridgeError(copy.deepcopy(failure.card)) from failure
        return copy.deepcopy(shared.result())


def _once_a_round(method: Callable[..., Any]) -> Callable[..., Any]:
    """Let all calls of a read (a bridge method without arguments) in one round share one answer.

    The read is guarded in here too: a failure becomes its card once, not once per caller.
    """
    read = _guarded(method)

    @functools.wraps(method)
    def wrapper(self):
        current = self._round
        if current is None:
            return read(self)
        return current.answer(method.__name__, lambda: read(self))

    return wrapper


class Bridge:
    """The engine reads and writes the app uses.

    Every method but `new_round` and `end_reads` is synchronous and may be slow (it can ask the
    container runtime or the stores), so screens call it from a thread worker. Every method raises
    only `BridgeError`, and a read `asyncio.CancelledError` once the app is closing.

    Several tabs show what `status` and `metrics` say, and ask for it at the same moment. All
    calls of one of the two in one round (`new_round`) share one read. Nothing else is shared.

    Attributes:
        ctx: The EngineContext the engine runs on.
    """

    def __init__(self, ctx: EngineContext, *, deps: dict | None = None):
        """Wrap an engine context.

        Args:
            ctx: The EngineContext (production, or one built on fakes in tests).
            deps: The step-function bundle the status document needs; None for the
                production one (built by the engine when status is read).
        """
        self.ctx = ctx
        self._reader = reading.Reader()
        self._deps = deps
        self._round: _Round | None = None

    @functools.cached_property
    def _reads(self) -> EngineContext:
        """`ctx` for what only reads: `end_reads` ends its programs.

        One for all reads: what Windows said is remembered by the `run` that asked.
        """
        return self._reader.context(self.ctx)

    def new_round(self) -> None:
        """Start a round of refreshing: what is asked from now on is read anew.

        Only what Windows said stays for a few seconds, such as its drive's free space on WSL2
        (`installer.windows_side.drive_free`).

        Call it before a refresh, whatever the reason for that is: what was read before may be
        older than the reason. A read that is still going goes on for those who asked before,
        and nobody who asks from now on gets its answer. Never blocks, so the event loop may
        call it. Before the first round (the app's install screens, say) every call reads for
        itself.
        """
        self._round = _Round()

    def end_reads(self, *, now: bool = False) -> None:
        """The app is closing: end the programs that only read for it, and start no other.

        Never blocks (see `installer.engine.reading.Reader.leave`).

        Args:
            now: Kill them at once.
        """
        self._reader.leave(now=now)

    @_guarded
    def findings(self) -> list[Finding]:
        """What the installer found on this machine.

        Returns:
            The findings, in the engine's order.
        """
        return findings.collect_findings(self._reads)

    @_guarded
    def plan(self) -> dict:
        """The read-only install plan for this clone.

        Returns:
            The ``install-plan`` document (questions with the recommended option first).
        """
        return plan.build_install_plan(self._reads, launcher=False)

    @_guarded
    def check_dir(self, path: str) -> list[PathCheck]:
        """Check a folder as a place to install embeddington. Changes nothing.

        Args:
            path: The folder as typed.

        Returns:
            One `PathCheck` per check.
        """
        ctx = self._reads
        return paths.check_install_dir(
            path,
            home=ctx.home,
            platform=ctx.platform,
            disk_usage=windows_side.disk_usage(ctx.run, platform=ctx.platform, env=ctx.env),
            holds_data=disk_room.holds_data(ctx.env, ctx.home),
        )

    @_guarded
    @_once_a_round
    def status(self) -> dict:
        """The ``status --json`` document, read once per round.

        Returns:
            The status document.
        """
        return bundle.status_document(self._reads, deps=self._deps)

    @_guarded
    @_once_a_round
    def metrics(self) -> dict:
        """Graph, container and volume numbers, read once per round.

        A section that can't be read carries its card.

        Returns:
            The ``metrics`` document.
        """
        return metrics.collect(self._reads)

    @_guarded
    def history(self, limit: int = 30) -> list[dict]:
        """Recorded install and update runs, newest first.

        Args:
            limit: Most runs to return.

        Returns:
            The run entries.
        """
        return history.read(self.ctx.state_dir(), limit)

    @_guarded
    def news(self) -> dict:
        """Which newer version is out and what it brings. Asks the clone's remote.

        Returns:
            The `installer.engine.code_news.News`, as a dict.
        """
        return dataclasses.asdict(code_news.look(self._reads))

    @_guarded
    def settings(self) -> list[SettingView]:
        """Every setting with its value and where the value came from.

        Returns:
            The settings, in registry order.
        """
        return settings.view(self._reads)

    @_guarded
    def set_setting(self, key: str, raw: str) -> SetOutcome:
        """Change one setting without ever prompting.

        It runs non-interactively, so a preview-first setting is queued in Pending (the
        app then opens its own review) and a just-do-it one is saved at once.

        Args:
            key: The setting's key.
            raw: The new value as typed.

        Returns:
            The `SetOutcome`.
        """
        quiet = dataclasses.replace(quiet_context(self.ctx, _drop), interactive=False)
        return settings.set_value(reading.limited_looks(quiet), key, raw)

    @_guarded
    def pending(self, include_resolved: bool = False) -> list[Proposal]:
        """The changes waiting for a person, oldest first.

        Args:
            include_resolved: Also list applied, rejected, failed and withdrawn ones.

        Returns:
            The proposals.
        """
        return pending.list_proposals(self.ctx, include_resolved=include_resolved)

    @_guarded
    def prepare(self, id: str) -> PreparedApproval:
        """Build the review of a waiting change, applying nothing.

        Args:
            id: The proposal's id.

        Returns:
            The `PreparedApproval` to show and later pass to `approve`.
        """
        return pending.prepare_approval(self._reads, id)

    @_guarded
    def approve(
        self, prepared: PreparedApproval, *, on_line: Callable[[str], None] | None = None
    ) -> Proposal:
        """Apply a reviewed change: the person pressed Approve in the app.

        Args:
            prepared: What `prepare` returned.
            on_line: Called with each line the change prints or streams.

        Returns:
            The Proposal, applied.
        """
        quiet = quiet_context(self.ctx, on_line or _drop)
        try:
            return pending.apply_prepared(quiet, prepared)
        finally:
            # The `LineSink`: hands on a last line without a newline. By now the change is applied
            # or has failed, so a line that nobody takes any more must not say otherwise.
            with contextlib.suppress(Exception):
                quiet.console.file.close()

    @_guarded
    def reject(self, id: str) -> Proposal:
        """Drop a waiting change without applying it.

        Args:
            id: The proposal's id.

        Returns:
            The Proposal, rejected.
        """
        return pending.reject(self.ctx, id)

    @_guarded
    def cards(self, limit: int = 20) -> list[dict]:
        """Recent error cards, newest first, each with ``at`` and ``flow``.

        Args:
            limit: Most cards to return.

        Returns:
            The cards.
        """
        return cards.recent_cards(self.ctx.state_dir(), limit)

    @_guarded
    def bundle(self) -> tuple[Path, str, bool]:
        """Write the debug bundle (mode 0600) and try to copy it with the engine's tools.

        The copy is the engine's allow-listed clipboard path (pbcopy, wl-copy, xclip,
        clip.exe), the one that can say whether it worked.

        Returns:
            ``(path, text, copied)``: where the file went, its text, and whether a
            clipboard tool took it.
        """
        text = bundle.build_bundle(self._reads, deps=self._deps)
        path = bundle.write_bundle(self.ctx, text)
        return path, text, bool(bundle.copy_to_clipboard(self.ctx, text))

    @_guarded
    def logs(self, service: str | None, lines: int) -> tuple[str, bool]:
        """Recent container logs, with secrets masked.

        Args:
            service: ``qdrant``, ``arango`` or ``embed``, or None for all three.
            lines: How many trailing lines per service.

        Returns:
            ``(text, any_readable)``.
        """
        return bundle.logs_report(self._reads, service=service, lines=lines)

    @_guarded
    def offered_releases(self) -> list[Offered]:
        """The releases the release index offers.

        Returns:
            One `Offered` per release.

        A failure gets the release feed's card: offline is EMB-41, with its network fix.
        """
        try:
            return release_choice.read_offered(self._reads.http_get)
        except SetupError:
            raise
        except Exception as exc:  # noqa: BLE001 - the release cards' table picks the card
            raise release_cards.release_error(exc) from exc

    @_guarded
    def release_state(self) -> dict:
        """What the install's release record says: its kind, default and each held release.

        The kind is the engine's own (`release_verbs.install_kind`), as in ``releases list``.

        Returns:
            ``{"install": "releases" | "single-release" | "none", "default": "current" or a
            release or None, "held": {name: {"mode": "follow-current" or "pinned",
            "last_update": {...} or None}}}``. A damaged record is the engine's card.
        """
        with release_cards.as_cards():
            current = release_state_mod.load(self.ctx.state_dir())
        kind = release_verbs.install_kind(self.ctx, current)
        if current is None:
            return {"install": kind, "default": None, "held": {}}
        return {
            "install": kind,
            "default": current.default_release,
            "held": {
                name: {"mode": held.mode, "last_update": held.last_update}
                for name, held in sorted(current.held.items())
            },
        }

    @_guarded
    def retires_on(self) -> str | None:
        """The date a single-release install's feed stops updating.

        Returns:
            ``"YYYY-MM-DD"`` (the feed's own date, else the built-in one), or None when
            nothing is installed. Not for a release install: the caller rules that out, as
            for `import_step.legacy_retires_on`.
        """
        return import_step.legacy_retires_on(self.ctx.env, self.ctx.home)

    @_guarded
    def uninstall_list(self) -> dict:
        """What ``embeddington uninstall`` lists before its questions. Changes nothing.

        Returns:
            ``{"items": [{"label", "detail", "kind", "word"}], "unseen": [sentence]}``: the
            command's own list, and a sentence for each thing that couldn't be read.
        """
        found = uninstall.survey(
            self._reads.run,
            self._reads.repo_root,
            env=self._reads.env,
            home=self._reads.home,
            platform=self._reads.platform,
        )
        items = [
            {"label": i.label, "detail": i.detail, "kind": i.kind, "word": i.word}
            for i in found.items
        ]
        return {"items": items, "unseen": found.unseen}

    @_guarded
    def background_run(self) -> dict | None:
        """The install or update that goes on in the background, looked at now.

        Only a lock and a small file are read, so this may be asked right before a run starts.

        Returns:
            A document with its ``flow``, or None when none is going.
        """
        return background.going(self.ctx.state_dir())

    @_guarded
    def run_in_front(self) -> str | None:
        """The install or update that another process runs outside the background, looked at now.

        Returns:
            One sentence that names it, or None when none is going.
        """
        return background.going_in_front(self.ctx.state_dir())

    def on_wsl2(self) -> bool:
        """Whether this is Linux inside Windows, where Claude can run on the Windows side.

        Returns:
            True on WSL2.
        """
        return self.ctx.platform == "wsl2"

    @_guarded
    def installed(self) -> bool:
        """Whether the install breadcrumb names this clone.

        Returns:
            True when ``<state>/install_path`` holds this clone's folder.
        """
        pointer = install_record.pointer_path(env=self.ctx.env, home=self.ctx.home)
        try:
            recorded = pointer.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return False
        if not recorded:
            return False
        return Path(recorded).resolve() == Path(self.ctx.repo_root).resolve()
