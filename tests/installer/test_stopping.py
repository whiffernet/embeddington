"""`installer.stopping` in this process; real runs are in engine/test_stopped_runs.py."""

import signal
import threading

from installer import stopping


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


def test_another_thread_changes_nothing():
    before, seen = _handlers(), []
    worker = threading.Thread(target=lambda: seen.append((stopping.run(lambda: 5), _handlers())))
    worker.start()
    worker.join()
    assert seen == [(5, before)]
