"""Shared harness for the terminal app's tests: run an app headless, press keys, wait on events.

``run_app`` drives one app inside ``asyncio.run`` with an overall timeout, and
``press_within`` fails a test whose key press doesn't finish in time, so a frozen app fails
fast instead of hanging the suite. No pytest-asyncio: each test runs its own event loop.

Waiting is on events, never on the clock (ruling R18): ``wait_until`` polls a condition,
and ``ready`` / ``on_top`` / ``mounted`` say when a screen or widget has really finished
mounting, so a key pressed next lands where the test means it to.
"""

import asyncio
import copy
import threading
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import Future

import pytest
from textual.app import App
from textual.pilot import Pilot
from textual.screen import Screen
from textual.widget import Widget

from installer.engine import cards, reading
from installer.runner import TimeoutExpired
from installer.tui import bridge as bridge_module
from tests.installer.engine.conftest import ctx_factory, fake  # noqa: F401 - shared fixtures

HARNESS_CLOSE = -1
"""The return code ``run_app`` closes an app with when the test left it running.

No real app exits with it, so a test that asserts its app quit (code 0) still has to quit it.
"""


def run_app(
    app: App,
    scenario: Callable[[Pilot], Awaitable[None]],
    *,
    size: tuple[int, int] = (100, 32),
    timeout: float = 20,
) -> None:
    """Run ``scenario`` against ``app`` headless, failing if it takes over ``timeout`` s.

    When the scenario ends with the app still running, the app is closed the way a person
    closes it, through ``App.exit`` (with :data:`HARNESS_CLOSE`). Textual's ``run_test``
    would otherwise take the screens down without it: ``is_attached`` then stays True while
    a screen's widgets are removed children first, so a worker result landing in that
    window passes its ``is_attached`` guard and looks for a panel that is already gone, a
    state the real app never reaches.

    Args:
        app: The Textual app.
        scenario: ``async (pilot) -> None``: the test's steps.
        size: The terminal size, as (columns, rows).
        timeout: Seconds the whole run may take.
    """

    async def go() -> None:
        async with app.run_test(size=size) as pilot:
            await scenario(pilot)
            if app.return_code is None:  # the test left it running: quit as a person would
                app.exit(return_code=HARNESS_CLOSE)

    asyncio.run(asyncio.wait_for(go(), timeout))


async def press_within(pilot: Pilot, *keys: str, seconds: float = 3.0) -> None:
    """Press each key in turn; fail the test when one doesn't complete in ``seconds``.

    Args:
        pilot: The app's pilot.
        *keys: Key names, as ``Pilot.press`` takes them.
        seconds: How long one press may take.
    """
    for k in keys:
        try:
            await asyncio.wait_for(pilot.press(k), seconds)
        except TimeoutError:
            pytest.fail(f"key {k!r} did not complete in {seconds}s")


# ---- waiting on events, never on the clock (ruling R18) ----------------------------------
#
# ``push_screen`` and ``mount`` put a screen or widget in place at once; its ``compose`` and
# ``on_mount`` run later on the message loop, and ``on_mount`` often moves focus. A test that
# presses a key as soon as a screen is "on top" races that ``on_mount`` and loses under load.
# Textual sets ``is_mounted`` only after Compose and Mount (``on_mount``) have been dispatched,
# and a widget's compose awaits the mounting of every child it yields, so "this node and
# everything under it is mounted" is the event to wait for.


def ready(node: Widget) -> bool:
    """True once ``node`` and every widget under it are mounted (composed, ``on_mount`` run).

    Args:
        node: A screen or widget.

    Returns:
        Whether a key pressed now reaches the node as it will stay, focus included.
    """
    return node.is_mounted and all(child.is_mounted for child in node.walk_children())


def on_top(app: App, kind: type[Screen]) -> bool:
    """True once a ``kind`` screen is the top screen and :func:`ready`.

    Args:
        app: The running app.
        kind: The screen class expected on top.

    Returns:
        Whether the top screen is a ready ``kind``.
    """
    screen = app.screen
    return isinstance(screen, kind) and ready(screen)


def mounted(node: Widget, selector: str) -> bool:
    """True once ``selector`` matches under ``node`` and every match is :func:`ready`.

    ``query`` finds a widget the moment ``mount`` inserts it, before its ``compose`` has run:
    a card found that way can still be empty.

    Args:
        node: Where to look (a screen or widget).
        selector: A CSS selector.

    Returns:
        Whether at least one match exists and all of them are ready.
    """
    found = node.query(selector)
    return bool(found) and all(ready(match) for match in found)


def describe(app: App) -> str:
    """The app's state in a few lines, for a test that gave up waiting.

    Args:
        app: The app.

    Returns:
        The screen stack (with each screen's readiness), the focused widget and the workers.
    """
    stack = [f"{type(s).__name__}{'' if ready(s) else ' (not ready)'}" for s in app.screen_stack]
    workers = [f"{w.name or '?'}[{w.group}]={w.state.name}" for w in app.workers]
    return f"stack={stack}\nfocused={app.focused!r}\nworkers={workers}"


async def wait_until(pilot: Pilot, condition: Callable[[], object], seconds: float = 5.0) -> None:
    """Pause until ``condition()`` is true; fail the test (with the app's state) if it isn't.

    Args:
        pilot: The app's pilot.
        condition: What to wait for, checked between short pauses.
        seconds: How long to wait before failing.
    """
    deadline = time.monotonic() + seconds
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"condition not met within {seconds}s\n{describe(pilot.app)}")
        await pilot.pause(0.02)


async def focus_and_press(pilot: Pilot, widget: Widget, *keys: str) -> None:
    """Focus ``widget`` once its screen is ready, wait until it has the focus, then press.

    ``Widget.focus`` lands on a later turn of the message loop, and a screen's ``on_mount``
    may move the focus after the test's own call: both are waited out here.

    Args:
        pilot: The app's pilot.
        widget: The widget to press the keys on.
        *keys: Key names, as ``Pilot.press`` takes them.
    """
    await wait_until(pilot, lambda: ready(widget.screen))
    widget.focus()
    await wait_until(pilot, lambda: pilot.app.focused is widget)
    await press_within(pilot, *keys)


def reads_in_flight(app: App) -> bool:
    """True while any control-center tab on the top screen still waits for an engine read.

    The tabs keep the reads they started in ``_inflight``. A test whose run ends a flow
    (which makes every tab read again) waits for those reads to land before it closes the
    app, so it never ends in the middle of a redraw.

    Args:
        app: The running app.

    Returns:
        Whether a tab has a read in flight.
    """
    return any(getattr(node, "_inflight", None) for node in app.screen.query("*"))


# ---- reads that a test holds ---------------------------------------------------------------


def late_card(*command: str, seconds: float = 30) -> dict:
    """The engine's card for a program that ran out of time.

    Args:
        *command: What was run, such as ``"docker", "stats"``.
        seconds: Its limit.

    Returns:
        The card, as the documents' ``unavailable`` holds it.
    """
    return cards.card(reading.ran_out(TimeoutExpired(list(command), seconds)))


WAIT = 5
"""Seconds a step of a test with threads may take before the test gives up."""

HOLD = 15
"""Seconds a held read lasts when nobody lets it go: longer than the steps of a slow test."""


class HeldReads:
    """An engine read that ends only when the test lets it. Call number N answers ``n: N``.

    Attributes:
        began: One event per call, set once that call is under way.
        let_go: One event per call; the call ends when it is set.
        fail: What a call raises, by its number (from 1).
        count: How many calls there were.
    """

    def __init__(self, answer: dict | None = None, *, calls: int = 20) -> None:
        """Hold every read until it is let go.

        Args:
            answer: The rest of what each call answers.
            calls: The most calls the test may see.
        """
        self.began = [threading.Event() for _ in range(calls)]
        self.let_go = [threading.Event() for _ in range(calls)]
        self.fail: dict[int, BaseException] = {}
        self.count = 0
        self._answer = answer or {}
        self._counting = threading.Lock()

    def __call__(self, *_args, **_how) -> dict:
        """Be the engine's function: wait to be let go, then answer or fail."""
        with self._counting:
            self.count += 1
            number = self.count
        self.began[number - 1].set()
        assert self.let_go[number - 1].wait(HOLD), f"read {number} was never let go"
        if number in self.fail:
            raise self.fail[number]
        return {**copy.deepcopy(self._answer), "n": number}

    def open_all(self) -> None:
        """Let every read end, the ones to come too."""
        for gate in self.let_go:
            gate.set()


class Joined:
    """Who waits for a read of the bridge that somebody else is making (see `joined`)."""

    def __init__(self) -> None:
        """Nobody waits yet."""
        self._reads: list[Future] = []
        self._changed = threading.Condition()

    def future(self) -> type[Future]:
        """The class the bridge makes its reads from: it says who waits for one."""
        outer = self

        class Watched(Future):
            waiting = 0

            def exception(self, timeout=None):
                if not self.done():
                    with outer._changed:
                        self.waiting += 1
                        outer._reads.append(self)
                        outer._changed.notify_all()
                return super().exception(timeout)

        return Watched

    def waiting(self) -> int:
        """The most callers that wait for one read right now."""
        return max((read.waiting for read in self._reads if not read.done()), default=0)

    def wait_for(self, callers: int) -> bool:
        """Wait until so many wait for one read.

        Args:
            callers: How many, without the one that reads.

        Returns:
            Whether they do; False when it took too long.
        """
        with self._changed:
            return self._changed.wait_for(lambda: self.waiting() == callers, WAIT)


@pytest.fixture
def joined(monkeypatch) -> Joined:
    """Says how many callers wait for a read of the bridge that another caller is making."""
    watch = Joined()
    monkeypatch.setattr(bridge_module, "Future", watch.future())
    return watch
