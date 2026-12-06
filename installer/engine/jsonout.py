"""One JSON document on stdout, and the exit codes engine verbs share."""

import contextlib
import json
import os
import sys

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2
EXIT_WAITING = 3


def emit(doc):
    """Print one JSON document to stdout; nothing else goes there.

    Args:
        doc: A dict with at least ``schema`` and ``kind`` keys.

    Raises:
        ValueError: If ``schema`` or ``kind`` is missing.
    """
    if "schema" not in doc or "kind" not in doc:
        raise ValueError("a JSON document needs 'schema' and 'kind'")
    print(json.dumps(doc, indent=2))


@contextlib.contextmanager
def stdout_to_stderr():
    """Send everything written to stdout inside the block to stderr instead.

    For a ``--json`` run whose steps print or stream a child's output: file descriptor 1
    is pointed at descriptor 2 (a child inherits that), and Python's ``sys.stdout`` at
    ``sys.stderr``. Both are put back when the block ends, even when it raises, so emit
    the JSON document after the block.

    Yields:
        None.
    """
    sys.stdout.flush()
    saved = os.dup(1)
    try:
        os.dup2(2, 1)
        with contextlib.redirect_stdout(sys.stderr):
            yield
    finally:
        try:
            sys.stdout.flush()  # anything buffered in the block still lands on stderr
        finally:
            os.dup2(saved, 1)
            os.close(saved)
