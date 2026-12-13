"""Shared harness for the terminal app's tests: run an app headless, press keys on a clock.

``run_app`` drives one app inside ``asyncio.run`` with an overall timeout, and
``press_within`` fails a test whose key press doesn't finish in time, so a frozen app fails
fast instead of hanging the suite. No pytest-asyncio: each test runs its own event loop.
"""

import asyncio
from collections.abc import Awaitable, Callable

import pytest
from textual.app import App
from textual.pilot import Pilot

from tests.installer.engine.conftest import ctx_factory, fake  # noqa: F401 - shared fixtures


def run_app(
    app: App,
    scenario: Callable[[Pilot], Awaitable[None]],
    *,
    size: tuple[int, int] = (100, 32),
    timeout: float = 20,
) -> None:
    """Run ``scenario`` against ``app`` headless, failing if it takes over ``timeout`` s.

    Args:
        app: The Textual app.
        scenario: ``async (pilot) -> None``: the test's steps.
        size: The terminal size, as (columns, rows).
        timeout: Seconds the whole run may take.
    """

    async def go() -> None:
        async with app.run_test(size=size) as pilot:
            await scenario(pilot)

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
