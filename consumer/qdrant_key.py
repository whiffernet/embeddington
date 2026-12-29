"""Which key a Qdrant is asked with.

This install's own Qdrant has its key in ``consumer/.env``. The installer makes it and compose
gives it to the container, so nobody types it. Everything here that talks to Qdrant asks this
module, and it alone decides who is sent what: the file's key goes to this install's Qdrant and
nowhere else; any other Qdrant gets ``QDRANT_API_KEY`` from the environment, if it is set.
Code that also fetches things that aren't a Qdrant uses `own_headers`.
"""

import os
import warnings
from pathlib import Path
from urllib.parse import urlsplit

from consumer import env_file

# The name Qdrant itself reads, so that compose can hand the line over as it is.
KEY = "QDRANT__SERVICE__API_KEY"
ENV_FILE = Path(__file__).resolve().parent / ".env"

_THIS_COMPUTER = {"127.0.0.1", "localhost", "::1"}
_PORT = 6333


def _is_ours(url):
    """Whether ``url`` is where this install's Qdrant answers, and nothing else."""
    try:
        parts = urlsplit(str(url))
        return parts.hostname in _THIS_COMPUTER and parts.port == _PORT
    except ValueError:  # no such port, or not a URL
        return False


def own_headers(url):
    """The headers for a request that may go anywhere: the key, only if ``url`` is our Qdrant.

    `headers` is for a URL known to be a Qdrant's: any other one gets ``QDRANT_API_KEY``. A
    general fetch has no such knowledge, so that key must not go with it.

    Args:
        url: Any URL at all.

    Returns:
        ``{"api-key": …}``, or an empty dict.
    """
    key = env_file.read_key(ENV_FILE, KEY) if _is_ours(url) else None
    return {"api-key": key} if key else {}


def for_url(url):
    """The key for the Qdrant at ``url``.

    Args:
        url: Any URL on a Qdrant. For one that may be something else, see `own_headers`.

    Returns:
        The key, or None when it is to be asked without one.
    """
    ours = env_file.read_key(ENV_FILE, KEY) if _is_ours(url) else None
    return ours or (os.environ.get("QDRANT_API_KEY") or "").strip() or None


def headers(url):
    """The headers that carry the key for ``url``: ``{"api-key": …}``, or none at all.

    Args:
        url: Any URL on that Qdrant.

    Returns:
        A dict to add to the request's headers.
    """
    key = for_url(url)
    return {"api-key": key} if key else {}


def sign(request):
    """Add the key to an ``httpx`` request; pass it to a client as ``auth=sign``.

    Args:
        request: The ``httpx.Request`` about to be sent.

    Returns:
        The same request.
    """
    request.headers.update(headers(request.url))
    return request


def library_client(url, **options):
    """A ``qdrant_client.QdrantClient`` for ``url``, with its key.

    Args:
        url: Base URL of the Qdrant.
        **options: Passed on to ``QdrantClient``.

    Returns:
        The client.
    """
    from qdrant_client import QdrantClient

    with warnings.catch_warnings():
        # It warns about a key on plain HTTP. Ours doesn't leave this computer.
        if _is_ours(url):
            warnings.filterwarnings("ignore", message="Api key is used with an insecure")
        return QdrantClient(url=url, api_key=for_url(url), **options)
