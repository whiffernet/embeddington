"""Time limits for the readings a person waits for: nothing behind them may hang for good.

The app's tabs share one reading of each document, so a program or a store that never answers
would keep them all waiting. The limits are given here, on the reading's side. An install, an
update, a repair and an uninstall use many of the same functions, and there a slow answer is
worth waiting for: they never come through this module.

A reading that runs out of time is an error like any other, and `ran_out` makes its card. The
metrics document has a place for each section's. For the status document, whose steps go on when
one answer is missing, the `Reading` keeps them.

Who reads may leave before the answer is there, as the app does when it is closed. A `Reader`
then ends what was started for it.
"""

from __future__ import annotations

import contextlib
import dataclasses
import itertools
from pathlib import PurePath

from installer import launchd, runner, windows_task
from installer.engine import cards
from installer.errors import Evidence, SetupError

COMMAND_SECONDS = 30
# `docker system df -v` measures every volume. On a busy computer it took 50 seconds.
VOLUMES_SECONDS = 120
STORE_SECONDS = 60  # for one call: a store that is importing answers a count slowly
Left = runner.Left
_ONLY_BUSY = "It may only be busy: try again in a few minutes"
_BUSY = f"{_ONLY_BUSY}. If it keeps happening, "
# What each store's client library raises, by name: importing them here would load both.
_STORES = {
    ("httpx", "TimeoutException"): ("Qdrant", "qdrant"),
    ("requests", "Timeout"): ("ArangoDB", "arango"),
}
# What a change asks before it writes anything. `windows_task` gives its own looks a limit.
_LOOKS = (["crontab", "-l"], ["launchctl", "print"])
# program -> (the status document's section it is asked for, the card's code, what happened,
# what to do when it keeps happening). Any other program has a card without a section.
_PROGRAMS = {
    "docker": (
        "stack",
        "EMB-21",
        "The container runtime didn't answer",
        "restart your container runtime, then run `embeddington start`.",
    ),
    "claude": (
        "claude",
        "EMB-52",
        "Claude Code didn't answer",
        "run `{asked}` in a terminal to see what it waits for.",
    ),
    "crontab": (
        "updates",
        "EMB-62",
        "Your crontab couldn't be read",
        "run `crontab -l` in a terminal to see what it waits for.",
    ),
    "powershell.exe": (
        "updates",
        "EMB-62",
        f"{windows_task.WHERE} didn't answer",
        "restart Windows.",
    ),
    "wslpath": ("updates", "EMB-62", "WSL2's `wslpath` didn't answer", "restart Windows."),
    "git": (
        "updates",
        "EMB-99",
        "git didn't answer",
        "run `git status` in the embeddington folder to see what it waits for.",
    ),
}


def ran_out(exc: BaseException) -> SetupError | None:
    """The card of a reading that ran out of time.

    Args:
        exc: What the reading raised.

    Returns:
        The card, which says what didn't answer and after how many seconds; None when ``exc``
        is anything else.
    """
    found = _late(exc)
    return None if found is None else found[1]


def _within(ctx, ask):
    """``ctx`` whose ``run`` goes through ``ask(cmd, run)``, and always has a time limit."""

    def run(cmd, *, timeout=None, **how):
        how |= {"timeout": COMMAND_SECONDS if timeout is None else timeout, "own_session": True}
        return ask(cmd, lambda: ctx.run(cmd, **how))

    return dataclasses.replace(ctx, run=run)


@contextlib.contextmanager
def limited(ctx):
    """For a document that can't do without an answer: it ends in the card of what ran out.

    Args:
        ctx: The EngineContext.

    Yields:
        The context to read with. Its programs have `COMMAND_SECONDS`, or the limit they are
        called with, and no terminal. After the block it runs them as ``ctx`` does: a change is
        applied with the very context it was looked at with.

    Raises:
        SetupError: What didn't answer in time.
    """
    within, looking = _within(ctx, lambda _cmd, ask: ask()), True

    def run(cmd, **how):
        return (within if looking else ctx).run(cmd, **how)

    try:
        yield dataclasses.replace(ctx, run=run)
    except Exception as exc:
        late = ran_out(exc)
        if late is None:
            raise
        raise late from exc
    finally:
        looking = False


class LookTimedOut(runner.TimeoutExpired, SetupError):
    """A look before or between writes that got no answer.

    Both kinds of error, so that nobody takes it for an answer: code that detects lets a
    timeout through, and code that has written something takes it back on a SetupError.
    """

    def __init__(self, cmd):
        """``cmd`` is what was run."""
        runner.TimeoutExpired.__init__(self, cmd, COMMAND_SECONDS)
        if PurePath(cmd[0]).name == "powershell.exe":  # its words are a script nobody can read
            SetupError.__init__(
                self,
                "EMB-62",
                f"{windows_task.WHERE} didn't answer within {COMMAND_SECONDS} seconds, "
                f"{windows_task.UNCHANGED}",
                f"{_BUSY}restart Windows.",
                evidence=Evidence("powershell.exe", None, ""),
            )
            return
        asked = " ".join(cmd[:2])
        left = launchd.UNCHANGED if cmd[0] == "launchctl" else "so your crontab was left alone."
        SetupError.__init__(
            self,
            "EMB-62",
            f"`{asked}` didn't answer within {COMMAND_SECONDS} seconds, {left}",
            f"{_ONLY_BUSY}. If it keeps happening, run `{asked}` in a terminal to see why.",
            evidence=Evidence(asked, None, ""),
        )


def limited_run(run):
    """``run`` for the nightly schedule: a look at it has a limit, and a change has none.

    Args:
        run: runner.run-compatible callable.

    Returns:
        A callable like it. A look that runs out of time raises `LookTimedOut`.
    """

    def limited(cmd, **how):
        if list(cmd[:2]) not in _LOOKS:
            return run(cmd, **how)
        try:
            return run(cmd, **{**how, "timeout": COMMAND_SECONDS, "own_session": True})
        except runner.TimeoutExpired:
            raise LookTimedOut(cmd) from None

    return limited


def limited_looks(ctx):
    """``ctx`` for a change made at once: what it reads has a limit, what it writes has none.

    Args:
        ctx: The EngineContext.

    Returns:
        The context to make the change with: its ``run`` is a `limited_run`.
    """
    return dataclasses.replace(ctx, run=limited_run(ctx.run))


class Reader:
    """Somebody who reads and may leave, such as the app. Only what reads belongs here."""

    def __init__(self) -> None:
        """Nobody has left yet, and nothing is read."""
        self._programs = runner.Readings()

    def context(self, ctx):
        """``ctx`` for what this reader reads.

        Args:
            ctx: The EngineContext.

        Returns:
            One whose programs have no terminal and end when the reader leaves, or after
            `COMMAND_SECONDS` when they are called without a limit. Once the reader has left,
            nothing is asked through it any more: it raises `Left`.
        """
        programs = self._programs

        def run(cmd, *, timeout=None, **how):
            programs.go_on()
            how |= {"timeout": COMMAND_SECONDS if timeout is None else timeout}
            return ctx.run(cmd, **{**how, "own_session": True, "among": programs})

        def http_get(*args, **how):
            programs.go_on()
            return ctx.http_get(*args, **how)

        return dataclasses.replace(ctx, run=run, http_get=http_get, go_on=programs.go_on)

    def leave(self, *, now: bool = False) -> None:
        """End the programs that read for this reader, and let no other start. Never blocks.

        A program that doesn't listen is killed two seconds later. A store that is being asked
        can't be ended: that one answer takes until it is there, or its time limit is over.

        Args:
            now: Kill them at once.
        """
        self._programs.end(now=now)


class Reading:
    """One document's reading under time limits. Nobody waits twice for what doesn't answer.

    Once a program has run out of time, this reading doesn't start it again: whatever asks for
    it gets the same error at once, and so the same card. The next reading starts afresh.

    Attributes:
        ctx: The context to read with. Every command it runs ends, and so does all that it
            started: after `COMMAND_SECONDS`, or the limit it is called with, ``run`` raises
            `runner.TimeoutExpired`.
        store_seconds: How long one call to a store may take. The metrics' queries to ArangoDB
            have longer (`consumer.writers.AQL_READ_TIMEOUT`).
        unavailable: The card of what ran out, by section of the status document. A section
            has one, for what ran out first.
    """

    def __init__(self, ctx) -> None:
        """Begin a reading.

        Args:
            ctx: The EngineContext.
        """
        self.ctx = _within(ctx, lambda cmd, ask: self._ask([cmd[0]], ask))
        self.store_seconds = STORE_SECONDS
        self.unavailable: dict[str, dict] = {}
        self._over: dict[str, Exception] = {}

    def count(self, ask):
        """A store's count for the status document, which shows one answer for both stores.

        Args:
            ask: Callable without arguments that asks a store.

        Returns:
            The callable to use in its place. It asks nothing once the other store or the
            container runtime ran out of time: then the answer couldn't be shown.
        """

        def asked():
            self.ctx.go_on()
            return ask()

        return lambda: self._ask(["a store", "docker"], asked)

    def _ask(self, whom, ask):
        """``ask()``, unless one of `whom` ran out before; the first of them is who is asked."""
        for name in whom:
            if name in self._over:
                raise self._over[name]
        try:
            return ask()
        except Exception as exc:
            found = _late(exc)
            if found is not None and found[0] is not None:
                self.unavailable.setdefault(found[0], cards.card(found[1]))
            if found is not None or isinstance(exc, runner.TimeoutExpired):
                self._over[whom[0]] = exc
            raise


def _late(exc: BaseException) -> tuple[str | None, SetupError] | None:
    """The section, if it has one, and the card of what ran out of time; or None."""
    if isinstance(exc, runner.TimeoutExpired):
        name = PurePath(exc.cmd[0]).name
        if name not in _PROGRAMS:
            said = f"{name} didn't answer within {exc.timeout:g} seconds."
            return None, SetupError("EMB-99", said, f"{_ONLY_BUSY}.")
        section, code, what, advice = _PROGRAMS[name]
        if name != exc.cmd[0] and name != "powershell.exe":
            section = None  # a try of one of several: what is shown doesn't hang on it
        words = [name, *exc.cmd[1:]]
        asked = " ".join(itertools.takewhile(lambda word: not word.startswith("-"), words))
        return section, SetupError(
            code,
            f"{what} within {exc.timeout:g} seconds{f' ({asked})' if ' ' in asked else ''}.",
            _BUSY + advice.format(asked=asked),
        )
    raised = getattr(exc, "source", exc)  # Qdrant's client wraps what its HTTP library raised
    for kind in type(raised).__mro__:
        store = _STORES.get((kind.__module__.partition(".")[0], kind.__name__))
        if store:
            name, service = store
            seconds = getattr(raised, "seconds", STORE_SECONDS)  # a query has longer
            command = f"embeddington logs --service {service}"
            return "stack", SetupError(
                "EMB-31",
                f"{name} didn't answer within {seconds:g} seconds.",
                f"{_BUSY}see what it says: {command}",
                fix_command=command,
            )
    return None
