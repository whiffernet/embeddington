"""`installer.stopping` in this process; real runs are in engine/test_stopped_runs.py."""

import signal
import threading

import pytest

from installer import stopping


@pytest.fixture(autouse=True)
def ctrl_c():
    """What this process does on Ctrl-C is as it was after each test."""
    before = signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGINT, before)


def _handlers():
    return [signal.getsignal(s) for s in stopping.SIGNALS]


def test_the_handlers_are_put_back(capsys):
    before = _handlers()
    during = []

    def work():
        during.extend(_handlers())
        signal.raise_signal(signal.SIGTERM)
        return 0

    assert stopping.run(work) == 128 + signal.SIGTERM
    assert not set(during) & set(before) and _handlers() == before
    assert stopping.run(lambda: 3) == 3 and _handlers() == before
    assert capsys.readouterr().err.count("Stopped.") == 1


@pytest.mark.parametrize("before", [signal.default_int_handler, signal.SIG_IGN])
def test_a_second_ctrl_c_needs_no_python(before):
    """Python waits for its threads at its end, and there a KeyboardInterrupt is a traceback."""

    def work():
        raise KeyboardInterrupt

    signal.signal(signal.SIGINT, before)
    assert stopping.run(lambda: 3) == 3 and signal.getsignal(signal.SIGINT) is before
    assert stopping.run(work) == 130
    ignored = before is signal.SIG_IGN
    assert signal.getsignal(signal.SIGINT) is (signal.SIG_IGN if ignored else signal.SIG_DFL)


def test_another_thread_changes_nothing():
    before, seen = _handlers(), []
    worker = threading.Thread(target=lambda: seen.append((stopping.run(lambda: 5), _handlers())))
    worker.start()
    worker.join()
    assert seen == [(5, before)]
