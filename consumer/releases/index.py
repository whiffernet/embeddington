"""Read the published release index and each release's own v5 feed.

The index is ``releases.json`` on the GitHub Release tag ``releases``. Each entry names a
release and the tag (``feed-<name>``) holding that release's v5 manifest and assets. A
manifest's asset names become local file names only through ``asset_path``. ``human_size`` is
the one way a release's sizes are shown.
"""

import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PureWindowsPath

from consumer.release_client import ReleaseClient
from embeddington.errors import ManifestError, SchemaVersionError
from embeddington.format.manifest import manifest_major, validate_manifest

_INDEX_MAJOR = 1
_FEED_MAJOR = 5
_NAME_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_STATUSES = frozenset({"current", "updated", "frozen"})


@dataclass(frozen=True)
class ReleaseEntry:
    """One release as listed in the index."""

    name: str
    label: str
    status: str
    feed_tag: str
    baseline_size_bytes: int
    disk_estimate_bytes: int
    frozen_on: str | None = None


@dataclass(frozen=True)
class ReleaseIndex:
    """The parsed release index; ``releases`` is newest first, as published."""

    schema_version: str
    current: str
    releases: tuple[ReleaseEntry, ...]

    def get(self, name: str) -> ReleaseEntry | None:
        """Return the entry called ``name``, or None when the index does not list it."""
        for entry in self.releases:
            if entry.name == name:
                return entry
        return None

    def names(self) -> list[str]:
        """Return every release name, in published order."""
        return [entry.name for entry in self.releases]


def _size(raw: dict, field: str, name: str) -> int:
    value = raw.get(field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ManifestError(f"release {name!r}: {field} must be a non-negative integer")
    return value


def _text(raw: dict, field: str, name: str) -> str:
    value = raw.get(field)
    if not isinstance(value, str) or not value:
        raise ManifestError(f"release {name!r}: {field} must be a non-empty string")
    return value


def _parse_entry(raw) -> ReleaseEntry:
    if not isinstance(raw, dict):
        raise ManifestError("release entry must be an object")
    name = raw.get("name")
    if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
        raise ManifestError(f"release name {name!r} must match {_NAME_RE.pattern}")
    status = raw.get("status")
    if status not in _STATUSES:
        raise ManifestError(f"release {name!r}: status {status!r} not one of {sorted(_STATUSES)}")
    frozen_on = None
    if status == "frozen":
        frozen_on = raw.get("frozen_on")
        try:
            if not isinstance(frozen_on, str) or not _DATE_RE.fullmatch(frozen_on):
                raise ValueError
            date.fromisoformat(frozen_on)
        except ValueError:
            raise ManifestError(
                f"release {name!r}: frozen release needs an ISO date in frozen_on"
            ) from None
    return ReleaseEntry(
        name=name,
        label=_text(raw, "label", name),
        status=status,
        feed_tag=_text(raw, "feed_tag", name),
        baseline_size_bytes=_size(raw, "baseline_size_bytes", name),
        disk_estimate_bytes=_size(raw, "disk_estimate_bytes", name),
        frozen_on=frozen_on,
    )


def parse_index(doc: dict) -> ReleaseIndex:
    """Validate a decoded ``releases.json`` and return it as a ReleaseIndex.

    Unknown extra keys are ignored so future fields do not break older clients.

    Args:
        doc: The decoded JSON document.

    Returns:
        The parsed index, releases in published order.

    Raises:
        ManifestError: On a wrong schema major, a bad or duplicate name, an unknown status,
            anything but exactly one ``current`` entry matching ``current``, a frozen entry
            without an ISO ``frozen_on``, or a size that is not a non-negative integer.
    """
    if not isinstance(doc, dict):
        raise ManifestError("release index must be an object")
    version = doc.get("schema_version")
    try:
        major = int(str(version).split(".")[0])
    except ValueError:
        major = None
    if major != _INDEX_MAJOR:
        raise ManifestError(f"release index schema_version {version!r} is not major {_INDEX_MAJOR}")
    raw_releases = doc.get("releases")
    if not isinstance(raw_releases, list):
        raise ManifestError("release index must list its releases")
    entries = tuple(_parse_entry(raw) for raw in raw_releases)
    names = [e.name for e in entries]
    if len(set(names)) != len(names):
        raise ManifestError("release index has a duplicate release name")
    current = [e for e in entries if e.status == "current"]
    if len(current) != 1:
        raise ManifestError("release index must have exactly one entry with status current")
    if doc.get("current") != current[0].name:
        raise ManifestError(
            f"release index current {doc.get('current')!r} is not the current entry "
            f"{current[0].name!r}"
        )
    return ReleaseIndex(schema_version=str(version), current=current[0].name, releases=entries)


def fetch_index(
    fetcher, repo: str, *, tag: str = "releases", asset: str = "releases.json"
) -> ReleaseIndex:
    """Download and parse the release index.

    Args:
        fetcher: Object with ``get(url) -> bytes``.
        repo: ``owner/name`` of the GitHub repository.
        tag: Release tag holding the index.
        asset: Asset name of the index.

    Returns:
        The parsed index.

    Raises:
        ManifestError: If the document is not JSON or fails validation.
        FileNotFoundError: If the fetcher reports the asset missing.
    """
    url = f"https://github.com/{repo}/releases/download/{tag}/{asset}"
    raw = fetcher.get(url)
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ManifestError(f"release index at {url} is not valid JSON") from exc
    return parse_index(doc)


def human_size(n: int) -> str:
    """Show a byte count the way the install wizard does, in decimal units.

    Below a gigabyte the size is whole megabytes ("628 MB"); from a gigabyte up it is
    gigabytes with one decimal place ("1.7 GB"). Both round half up, and a size that rounds to
    1000 MB is shown as "1.0 GB". A non-empty size is never shown as "0 MB".

    Args:
        n: A size in bytes.

    Returns:
        The size, for example "628 MB" or "1.7 GB".

    Raises:
        ValueError: ``n`` is not a non-negative integer.
    """
    if isinstance(n, bool) or not isinstance(n, int) or n < 0:
        raise ValueError(f"size {n!r} is not a non-negative number of bytes")
    megabytes = (n + 500_000) // 1_000_000
    if megabytes < 1000:
        return f"{max(megabytes, 1) if n else 0} MB"
    tenths = (n + 50_000_000) // 100_000_000
    return f"{tenths // 10}.{tenths % 10} GB"


def feed_client(fetcher, repo: str, entry: ReleaseEntry) -> ReleaseClient:
    """Return a ReleaseClient reading ``entry``'s own feed tag."""
    return ReleaseClient(fetcher, repo, diffs_tag=entry.feed_tag)


def fetch_feed_manifest(client: ReleaseClient, entry: ReleaseEntry) -> dict:
    """Fetch a release's feed manifest and check it is a v5 manifest for that release.

    Args:
        client: A client from ``feed_client`` for the same entry.
        entry: The release the feed is expected to belong to.

    Returns:
        The validated manifest.

    Raises:
        SchemaVersionError: If the manifest's schema major is not 5.
        ManifestError: If the manifest is invalid or names a different release.
    """
    manifest = client.fetch_manifest()
    validate_manifest(manifest)
    major = manifest_major(manifest)
    if major != _FEED_MAJOR:
        raise SchemaVersionError(
            f"feed {entry.feed_tag!r} has schema major {major}, expected {_FEED_MAJOR}"
        )
    if manifest["release"] != entry.name:
        raise ManifestError(
            f"feed {entry.feed_tag!r} is for release {manifest['release']!r}, expected "
            f"{entry.name!r}"
        )
    return manifest


def asset_path(scratch: Path, name) -> Path:
    """Return where to download the manifest asset ``name``: ``scratch / name``.

    A manifest is published data, so its asset names are checked before they touch a path.
    Only a plain file name is accepted, so a download can never land outside ``scratch``,
    and nothing outside it is removed afterwards.

    Args:
        scratch: The directory downloads go to.
        name: An asset name from a manifest.

    Returns:
        The path inside ``scratch``.

    Raises:
        ManifestError: ``name`` is not a string, is empty, ``.`` or ``..``, holds a ``/``, a
            ``\\`` or a NUL, or is absolute or carries a drive.
    """
    if (
        not isinstance(name, str)
        or name in ("", ".", "..")
        or any(c in name for c in ("/", "\\", "\x00"))
        or Path(name).is_absolute()
        or PureWindowsPath(name).drive
    ):
        raise ManifestError(f"manifest asset name {str(name)[:80]!r} is not a plain file name")
    return Path(scratch) / name
