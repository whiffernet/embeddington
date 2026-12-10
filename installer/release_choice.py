"""The release choice a fresh install offers, in the words the wizard and the plan share.

The wizard prints one row per offered release (label, status, download size, disk estimate)
and offers them all; the install plan asks the same choice as its ``releases`` question.

Standard library only (plus ``consumer.releases.sizes``, which is too): the launcher builds
the plan before the clone has any of its packages, so ``parse_offered`` reads the release
index itself instead of through ``consumer.releases.index``. It checks only what the choice
shows; the engine validates the whole index again before anything is added.
"""

import http.client
import json
import re
from dataclasses import dataclass

from consumer.releases.sizes import human_size

# The release index the engine reads (``consumer.releases.index.fetch_index`` with
# ``installer.engine.release_changes.FEED_REPO``); a test keeps the two the same.
INDEX_URL = "https://github.com/whiffernet/embeddington/releases/download/releases/releases.json"
HEADER = "This install can hold these ServiceNow releases:"
_WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STATUSES = frozenset({"current", "updated", "frozen"})


@dataclass(frozen=True)
class Offered:
    """One offered release, with the fields of ``ReleaseEntry`` the choice shows."""

    name: str
    label: str
    status: str
    baseline_size_bytes: int
    disk_estimate_bytes: int
    frozen_on: str | None = None


def count_word(n: int) -> str:
    """``n`` spelled out up to ten ("three"); a larger count as digits."""
    return _WORDS[n] if 0 <= n < len(_WORDS) else str(n)


def status_words(entry) -> str:
    """``"current"``, ``"frozen since 2026-12-05"`` or the index's status."""
    return f"frozen since {entry.frozen_on}" if entry.frozen_on else entry.status


def rows(entries) -> list[str]:
    """The header and one numbered row per release, columns lined up.

    Args:
        entries: Offered releases (``ReleaseEntry`` or `Offered`), in index order.

    Returns:
        ``["This install can hold these ServiceNow releases:", "  1  Brazil     current ..."]``.
    """
    entries = list(entries)
    number = len(str(len(entries)))
    label = max((len(e.label) for e in entries), default=0)
    status = max((len(status_words(e)) for e in entries), default=0)
    out = [HEADER]
    for n, e in enumerate(entries, 1):
        out.append(
            f"  {n:>{number}}  {e.label:<{label}}  {status_words(e):<{status}} "
            f"{human_size(e.baseline_size_bytes)} download  ~{human_size(e.disk_estimate_bytes)} "
            "disk"
        )
    return out


def all_label(entries) -> str:
    """``"All three: 1.7 GB download, about 6.9 GB on disk"``; a lone release by its label."""
    entries = list(entries)
    download = sum(e.baseline_size_bytes for e in entries)
    disk = sum(e.disk_estimate_bytes for e in entries)
    head = entries[0].label if len(entries) == 1 else f"All {count_word(len(entries))}"
    return f"{head}: {human_size(download)} download, about {human_size(disk)} on disk"


def entry_words(entry) -> str:
    """``"current, 628 MB download, about 2.5 GB on disk"``."""
    return (
        f"{status_words(entry)}, {human_size(entry.baseline_size_bytes)} download, about "
        f"{human_size(entry.disk_estimate_bytes)} on disk"
    )


def _size(raw, field):
    value = raw.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{field} is not a size")
    return value


def parse_offered(text: str) -> list[Offered]:
    """The offered releases in a release index document, in its order.

    Args:
        text: The index's JSON text.

    Returns:
        One `Offered` per release.

    Raises:
        ValueError: The text is not JSON, or a release the choice shows is malformed (a bad
            name, label, status, frozen date or size), or there are none.
    """
    doc = json.loads(text)
    releases = doc.get("releases") if isinstance(doc, dict) else None
    if not isinstance(releases, list) or not releases:
        raise ValueError("the release index lists no releases")
    found = []
    for raw in releases:
        if not isinstance(raw, dict):
            raise ValueError("a release entry is not an object")
        name, label, status = raw.get("name"), raw.get("label"), raw.get("status")
        if not isinstance(name, str) or not _NAME.fullmatch(name):
            raise ValueError(f"release name {name!r} is not valid")
        if not isinstance(label, str) or not label.strip() or status not in _STATUSES:
            raise ValueError(f"release {name!r} has no label or a status not known here")
        frozen_on = raw.get("frozen_on") if status == "frozen" else None
        if status == "frozen" and not (isinstance(frozen_on, str) and _DATE.fullmatch(frozen_on)):
            raise ValueError(f"frozen release {name!r} has no date")
        found.append(
            Offered(
                name=name,
                label=label.strip(),
                status=status,
                baseline_size_bytes=_size(raw, "baseline_size_bytes"),
                disk_estimate_bytes=_size(raw, "disk_estimate_bytes"),
                frozen_on=frozen_on,
            )
        )
    if len({o.name for o in found}) != len(found):
        raise ValueError("the release index names a release twice")
    return found


def read_offered(http_get, *, timeout=10) -> list[Offered]:
    """Download the release index and return its offered releases.

    Args:
        http_get: ``(url, timeout=) -> (status, body)``, as ``runner.http_get``.
        timeout: Seconds to wait.

    Returns:
        The offered releases (see `parse_offered`).

    Raises:
        OSError: The index couldn't be downloaded (any status but 200 included, and an HTTP
            protocol error, such as an answer that breaks off part way, R87).
        ValueError: It isn't a release index this choice can show.
    """
    try:
        status, body = http_get(INDEX_URL, timeout=timeout)
    except http.client.HTTPException as exc:  # not an OSError: callers degrade on OSError
        raise OSError(f"the release index answer broke off ({type(exc).__name__})") from exc
    if status != 200:
        raise OSError(f"the release index answered HTTP {status}")
    return parse_offered(body)
