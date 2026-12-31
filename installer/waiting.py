"""Say what the installer is waiting for, and for how long.

On a terminal the wait is one live line. Anywhere else (the app reads the installer through
a pipe, and so does a log file) that line would print nothing at all, and the longest wait
of an install, the search model's download, would look like a hang (issue 223). There, the
wait is a line of its own, repeated every `REPEAT_SECONDS` with the time so far.

`Waiting` is for a loop that checks again and again and can say so itself. `Phases` is for work
that is busy inside one long call, where only another thread can speak (issue 253).
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable

from rich.text import Text

REPEAT_SECONDS = 30
SLOW_AFTER = 120  # seconds before anything is called slow: "under a minute" was announced, too
# Two lines, because the app's log doesn't wrap one.
SLOWER = "This takes longer than the estimate, as it does on a slower computer or connection."
STILL_WORKING = "It is still working on it."


def elapsed_text(seconds: float) -> str:
    """Return a running time in short words.

    Args:
        seconds: Seconds since it started.

    Returns:
        ``"42s"``, ``"3m 10s"`` or, from an hour, ``"1h 02m"``.
    """
    whole = max(0, int(seconds))
    if whole < 60:
        return f"{whole}s"
    if whole < 3600:
        return f"{whole // 60}m {whole % 60:02d}s"
    return f"{whole // 3600}h {whole % 3600 // 60:02d}m"


class Waiting:
    """A wait, said out loud. Use it with ``with``, and call `tick` after each failed check.

    Nothing is written to a log until the first `tick`, so a wait that is over at once (the
    services were already up) says nothing.

    Attributes:
        live: The line a terminal shows now.
    """

    def __init__(self, console, first: str, what: str) -> None:
        """Keep the words.

        Args:
            console: The Rich console to say it on.
            first: The whole sentence that opens the wait.
            what: What it waits for, as in ``Still waiting for {what}``.
        """
        self._console, self._first, self._what = console, first, what
        self._said_at: float | None = None
        self._status = None
        self.live = first

    def __enter__(self) -> Waiting:
        """Show the live line, on a terminal that can."""
        if self._console.is_terminal and not self._console.is_dumb_terminal:
            self._status = self._console.status(self._styled())
            self._status.__enter__()
        return self

    def __exit__(self, *exc) -> None:
        """Take the live line away."""
        if self._status is not None:
            self._status.__exit__(*exc)

    def _styled(self) -> Text:
        return Text(self.live, style="cyan")

    def tick(self, elapsed: float) -> None:
        """Still not there: say so.

        Args:
            elapsed: Seconds this has waited.
        """
        if self._status is not None:
            self.live = f"{self._first} {elapsed_text(elapsed)}"
            self._status.update(self._styled())
        elif self._said_at is None:
            self._say(self._first, elapsed)
        elif elapsed - self._said_at >= REPEAT_SECONDS:
            self._say(f"Still waiting for {self._what}: {elapsed_text(elapsed)} so far.", elapsed)

    def _say(self, line: str, elapsed: float) -> None:
        self._console.print(Text(line), soft_wrap=True)
        self._said_at = elapsed


class Phases:
    """The phases of long work that can't call back while one runs, such as a release's add.

    Use it with ``with``. `start` says a phase's line at once. While the phase runs, a thread
    says every `REPEAT_SECONDS` that it still does, and for how long. A phase ends where the
    next one starts, and the last one with the ``with``, however that ends.

    One lock covers saying a line and changing the phase, so a repeat never comes after the
    next phase's line or after the end. A repeat that can't be said makes the thread quiet;
    it never changes how the work ends.
    """

    def __init__(
        self,
        say: Callable[[str], None],
        *,
        estimate: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[threading.Event, float], bool] | None = None,
    ) -> None:
        """Keep how to speak; nothing runs before the ``with``.

        Args:
            say: Says one line. The thread calls it too.
            estimate: Seconds the whole work was said to take, or None when nobody said.
            clock: Seconds that only go up.
            wait: The thread's pause, for tests: ``(ended, seconds) -> whether ended is set``.
        """
        self._say = say
        self._clock = clock
        self._wait = wait or threading.Event.wait
        self._lock = threading.Lock()
        self._ended = threading.Event()
        self._thread: threading.Thread | None = None
        self._exit: SystemExit | None = None
        self.begin(estimate=estimate)

    def __enter__(self) -> Phases:
        """Start the thread that repeats."""
        thread = threading.Thread(target=self._repeat, name="still-running", daemon=True)
        with contextlib.suppress(RuntimeError):  # no thread to be had: the work goes on, quietly
            thread.start()
            self._thread = thread
        return self

    def __exit__(self, *exc) -> None:
        """End the last phase and the thread."""
        self._ended.set()
        self.now(None)
        if self._thread is not None:
            self._thread.join()

    def begin(self, *, estimate: float | None = None) -> None:
        """Begin the work anew, at zero and in no phase: the next of several adds.

        Args:
            estimate: Seconds this one was said to take, or None when nobody said.

        Raises:
            SystemExit: See `check`.
        """
        with self._lock:
            self._still: str | None = None
            self._estimate = estimate
            self._began = self._clock()
            self._said_slow = False
            self._stop_if_told()

    def check(self) -> None:
        """Stop here if the thread was told to end the program.

        A console muted by a closed pipe raises nothing more, so a plain line doesn't stop the
        work any longer. `start` and `begin` check; call this before anything that can't be
        taken back and that neither of them comes before.

        Raises:
            SystemExit: What ``say`` raised in the thread.
        """
        with self._lock:  # the thread keeps it before it lets go of the lock
            self._stop_if_told()

    def _stop_if_told(self) -> None:
        if self._exit is not None:
            raise self._exit

    def start(self, line: str, still: str) -> None:
        """Say that a phase starts, and make it the running one.

        Args:
            line: The whole line to say now.
            still: What runs, as in ``Still {still}: 30s so far.``

        Raises:
            Exception: Whatever ``say`` raises, or the SystemExit it raised in the thread.
        """
        with self._lock:
            self._still = None
            self._stop_if_told()
            self._say(line)
            self._run(still)

    def now(self, still: str | None) -> None:
        """Change what runs without a line of its own.

        Args:
            still: What runs now, or None when no phase does.
        """
        with self._lock:
            self._run(still)

    def _run(self, still: str | None) -> None:
        self._still = still
        self._started = self._said_at = self._clock()

    def _repeat(self) -> None:
        """The thread: sleep until a repeat may be due, and say it if it is."""
        pause: float = REPEAT_SECONDS
        try:
            while not self._wait(self._ended, pause):
                with self._lock:
                    if self._ended.is_set():
                        return
                    try:
                        pause = self._speak()
                    except SystemExit as stop:
                        # Rich ends the program so when its pipe is closed, and mutes the
                        # console. Here that would only end the thread, so `check` raises it
                        # where the work goes on.
                        self._exit = stop
                        return
        except BaseException:  # noqa: BLE001 - the work matters, not what is said about it
            return

    def _speak(self) -> float:
        """Say the repeat that is due, if one is; return the seconds until one can be."""
        now = self._clock()
        if self._still is None:
            return REPEAT_SECONDS  # a phase that starts meanwhile has its first one later
        left = self._said_at + REPEAT_SECONDS - now
        if left > 0:
            return left
        self._said_at = now
        self._say(f"Still {self._still}: {elapsed_text(now - self._started)} so far.")
        if self._estimate and not self._said_slow:
            if now - self._began > max(2 * self._estimate, SLOW_AFTER):
                self._said_slow = True
                self._say(SLOWER)
                self._say(STILL_WORKING)
        return REPEAT_SECONDS
