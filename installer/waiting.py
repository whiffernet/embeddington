"""Say what the installer is waiting for, and for how long.

On a terminal the wait is one live line. Anywhere else (the app reads the installer through
a pipe, and so does a log file) that line would print nothing at all, and the longest wait
of an install, the search model's download, would look like a hang (issue 223). There, the
wait is a line of its own, repeated every `REPEAT_SECONDS` with the time so far.
"""

from __future__ import annotations

from rich.text import Text

REPEAT_SECONDS = 30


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
