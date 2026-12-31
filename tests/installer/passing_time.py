"""Time that passes when a test says so, for `installer.waiting.Phases`.

The thread of a `Phases` runs for real, but it pauses on this clock: `PassingTime.passes` moves
the clock on, wakes the thread each time its pause is over, and returns once it sleeps again.
Every wait is on a semaphore, so no test waits for real seconds.
"""

from __future__ import annotations

import threading

from installer import waiting

SAFETY = 20  # seconds until a wait in a broken test gives up; a passing test never waits them


class _Pause:
    """The pauses of one `Phases`' thread."""

    def __init__(self, time: PassingTime) -> None:
        self.thread: threading.Thread | None = None
        self.left: float | None = None  # what is left of the pause; None while it is awake
        self.stuck = False  # it slept on when the test had long gone past it
        self._time = time
        self._asked = 0.0
        self._asleep = threading.Semaphore(0)
        self._go = threading.Semaphore(0)

    def wait(self, ended: threading.Event, seconds: float) -> bool:
        """What the thread calls: until the test's clock is there, or the phases end."""
        if self.thread is None:
            self.thread = threading.current_thread()
            really_set = ended.set

            def set_and_wake() -> None:
                really_set()
                self._go.release()

            ended.set = set_and_wake  # type: ignore[method-assign]
            if ended.is_set():
                return True
        self._asked = seconds
        self._asleep.release()
        if not self._go.acquire(timeout=SAFETY):
            self.stuck = True
            return True
        self._time.on_wake()
        return ended.is_set() and not self._time.never_says_ended

    def settle(self) -> None:
        """Wait until the thread sleeps."""
        if self.left is None:
            assert self._asleep.acquire(timeout=SAFETY), "the thread does not pause any more"
            assert self._asked > 0, "a pause of nothing would keep a processor busy"
            self.left = self._asked

    def wake(self) -> None:
        """End the pause."""
        self.left = None
        self._go.release()


class PassingTime:
    """A clock for `waiting.Phases`, moved by the test. It serves one `Phases` after another.

    Attributes:
        now: What the clock says.
        pauses: One for each `Phases` made on this clock.
        on_wake: Called in the thread as its pause ends, before it looks at anything.
        never_says_ended: Whether a pause hides that the phases ended while it was over.
    """

    def __init__(self, now: float = 1000.0) -> None:
        self.now = now
        self.pauses: list[_Pause] = []
        self.on_wake = lambda: None
        self.never_says_ended = False
        self._make = waiting.Phases

    @property
    def threads(self) -> list[threading.Thread]:
        """The threads that have paused on this clock."""
        return [pause.thread for pause in self.pauses if pause.thread is not None]

    def phases(self, say, **kwargs) -> waiting.Phases:
        """Return a `Phases` on this clock, which fails the test when its thread did not end."""
        pause = _Pause(self)
        self.pauses.append(pause)

        class Watched(self._make):  # type: ignore[misc, name-defined]
            def __exit__(self, *exc) -> None:
                super().__exit__(*exc)
                assert not pause.stuck, "the thread paused again after the phases had ended"

        return Watched(say, clock=lambda: self.now, wait=pause.wait, **kwargs)

    def patch(self, monkeypatch) -> PassingTime:
        """Put every `Phases` the installer makes on this clock."""
        monkeypatch.setattr(waiting, "Phases", self.phases)
        return self

    def passes(self, seconds: float) -> None:
        """Let ``seconds`` pass, with the thread awake whenever its pause is over."""
        end = self.now + seconds
        if not self.pauses:  # nobody speaks: time passes all the same
            self.now = end
            return
        pause = self.pauses[-1]
        pause.settle()
        while self.now + pause.left <= end:
            self.now += pause.left
            pause.wake()
            pause.settle()
        pause.left -= end - self.now
        self.now = end

    def passes_until_the_thread_ends(self) -> None:
        """Let the pause run out, and wait for a thread that ends by itself."""
        pause = self.pauses[-1]
        pause.settle()
        self.now += pause.left
        pause.wake()
        pause.thread.join(SAFETY)
        assert not pause.thread.is_alive()
