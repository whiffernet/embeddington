"""How a run ends when somebody stops it: in order, and with a trace.

Ctrl-C already raises KeyboardInterrupt. `kill`, the app's Stop (both SIGTERM) and a terminal
that is closed (SIGHUP) end Python on the spot, so nothing could write down that the run was
stopped, or clean up behind it. `run` makes those two raise as well. KeyboardInterrupt isn't
an Exception, so a step that catches every error doesn't catch it.

Python then still waits for its threads, one that asks a database for example. A second Ctrl-C
ends that wait at once, and without a traceback.
"""

from __future__ import annotations

import contextlib
import signal
import sys
import threading
from collections.abc import Callable, Iterator

SIGNALS = (signal.SIGTERM, signal.SIGHUP)


class Stopped(KeyboardInterrupt):
    """A signal asked this process to stop.

    Attributes:
        signum: The signal.
    """

    def __init__(self, signum: int):
        super().__init__(signum)
        self.signum = signum


@contextlib.contextmanager
def _raising() -> Iterator[None]:
    """Make the first of `SIGNALS` raise `Stopped`; put the handlers back afterwards.

    A signal that is ignored stays ignored (``nohup`` starts a program that way), and only
    the main thread can do this: anywhere else, nothing changes.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    before = {s: signal.getsignal(s) for s in SIGNALS}
    ours = [s for s, handler in before.items() if handler is signal.SIG_DFL]

    def stop(signum, _frame):
        for s in ours:  # the next one must not cut short what this one sets off
            signal.signal(s, lambda *_: None)
        raise Stopped(signum)

    for s in ours:
        signal.signal(s, stop)
    try:
        yield
    finally:
        for s in ours:
            signal.signal(s, before[s])


def run(work: Callable[[], int]) -> int:
    """Do ``work``, a command's whole job; when it is stopped, say so in one line.

    Args:
        work: Returns the exit code.

    Returns:
        Its exit code, or 128 plus the signal's number when it was stopped, as a shell has it.
    """
    try:
        with _raising():
            return work()
    except KeyboardInterrupt as exc:
        if threading.current_thread() is threading.main_thread():
            if signal.getsignal(signal.SIGINT) is signal.default_int_handler:
                signal.signal(signal.SIGINT, signal.SIG_DFL)
        with contextlib.suppress(OSError):  # the terminal may be gone
            print("Stopped. Run it again when you're ready.", file=sys.stderr, flush=True)
        return 128 + getattr(exc, "signum", signal.SIGINT)
