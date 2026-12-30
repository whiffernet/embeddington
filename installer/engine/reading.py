"""Time limits for the readings a person waits for: nothing behind them may hang for good.

The app's tabs share one reading of each document, so a program or a store that never answers
would keep them all waiting. The limits are given here, on the reading's side. An install, an
update, a repair and an uninstall use many of the same functions, and there a slow answer is
worth waiting for: they never come through this module.

A reading that runs out of time is an error like any other. `ran_out` makes its card.
"""

from __future__ import annotations

import dataclasses
import itertools

from installer import runner
from installer.errors import SetupError

COMMAND_SECONDS = 30
# `docker system df -v` measures every volume. On a busy computer it took 50 seconds.
VOLUMES_SECONDS = 120
STORE_SECONDS = 60  # for one call: a store that is importing answers a count slowly
_BUSY = "It may only be busy: try again in a few minutes. If it keeps happening, "
# What each store's client library raises, by name: importing them here would load both.
_STORES = {
    ("httpx", "TimeoutException"): ("Qdrant", "qdrant"),
    ("requests", "Timeout"): ("ArangoDB", "arango"),
}


def limited(ctx):
    """``ctx`` for a reading: every command it runs ends, and so does all that it started.

    Args:
        ctx: The EngineContext.

    Returns:
        A copy whose ``run`` gives a command `COMMAND_SECONDS`, or the limit it is called with,
        and raises `runner.TimeoutExpired` when that is over.
    """

    def run(cmd, *, timeout=None, **how):
        limit = COMMAND_SECONDS if timeout is None else timeout
        return ctx.run(cmd, timeout=limit, **{**how, "own_session": True})

    return dataclasses.replace(ctx, run=run)


def ran_out(exc: BaseException) -> SetupError | None:
    """The card of a reading that ran out of time.

    Args:
        exc: What the reading raised.

    Returns:
        The card, which says what didn't answer and after how many seconds; None when ``exc``
        is anything else.
    """
    if isinstance(exc, runner.TimeoutExpired):
        asked = " ".join(itertools.takewhile(lambda word: not word.startswith("-"), exc.cmd))
        return SetupError(
            "EMB-21",
            f"The container runtime didn't answer within {exc.timeout:g} seconds ({asked}).",
            f"{_BUSY}restart your container runtime, then run `embeddington start`.",
        )
    raised = getattr(exc, "source", exc)  # Qdrant's client wraps what its HTTP library raised
    for kind in type(raised).__mro__:
        store = _STORES.get((kind.__module__.partition(".")[0], kind.__name__))
        if store:
            name, service = store
            command = f"embeddington logs --service {service}"
            return SetupError(
                "EMB-31",
                f"{name} didn't answer within {STORE_SECONDS:g} seconds.",
                f"{_BUSY}see what it says: {command}",
                fix_command=command,
            )
    return None
