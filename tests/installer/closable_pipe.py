"""A console on a pipe whose reader can go away, for tests within one process.

Rich answers a broken pipe by muting the console, pointing the process's stdout at
``/dev/null`` and raising SystemExit. The second of these would take pytest's own stdout away,
so this console does the other two. ``tests/installer/engine/test_slow_adds.py`` has the real
thing, in processes of their own.
"""

import io

from rich.console import Console


class _Pipe(io.StringIO):
    reader_gone = False

    def write(self, text):
        if self.reader_gone:
            raise BrokenPipeError("the reader is gone")
        return super().write(text)


class PipeConsole(Console):
    """A Rich console that writes to such a pipe; ``file.getvalue()`` is what arrived."""

    def __init__(self):
        super().__init__(file=_Pipe(), force_terminal=False, width=200)

    def on_broken_pipe(self):
        """Mute and end the program, as Rich does."""
        self.quiet = True
        raise SystemExit(1)

    def closes_during(self, holder, op, time):
        """Let the reader go away while ``holder``'s ``op`` runs, and the thread notice it.

        Args:
            holder: The fake that has the op.
            op: The op's name; only its first call is meant.
            time: The `PassingTime` the phases run on.
        """
        does, calls = getattr(holder, op), []

        def closing(*args, **kwargs):
            calls.append(op)
            if len(calls) == 1:
                self.file.reader_gone = True
                time.passes_until_the_thread_ends()
            return does(*args, **kwargs)

        setattr(holder, op, closing)
