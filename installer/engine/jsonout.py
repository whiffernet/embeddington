"""One JSON document on stdout, and the exit codes engine verbs share."""

import json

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
