"""Apply one held release's diffs in order, advancing that release's cursor after each.

A release's diffs live on its own feed tag, the one its ``ReleaseClient`` reads. Every diff's
asset name is checked to be a plain file name before anything is downloaded. Each diff is then
downloaded (sha256 verified), applied in merge mode with ``apply_release_diff`` (which refuses
a bad bundle whole, before writing), and only then is the release's cursor in the state moved
on. A failure stops the chain with the cursor at the last diff that fully applied.
"""

from functools import partial

from consumer.fetcher import discard
from consumer.releases import state as state_mod
from consumer.releases.errors import ReleaseNotHeld
from consumer.releases.index import asset_path
from consumer.releases.lock import install_lock
from embeddington.apply.apply_release import apply_release_diff
from embeddington.errors import ChainGapError
from embeddington.format import bundle


def apply_chain(release, diffs, *, client, qdrant, arango, state_dir, work_dir) -> int:
    """Download, verify and apply ``diffs`` for ``release``, saving its cursor after each.

    Args:
        release: The held release the diffs belong to.
        diffs: Manifest diff entries, in chain order (``prev_sha``, ``head_sha``, ``asset``,
            ``sha256``), each following the cursor the state holds for ``release``.
        client: The release's ``ReleaseClient`` (from ``feed_client``); its ``diffs_tag`` is
            where the diff assets live.
        qdrant: A Qdrant writer (``ReleaseQdrantWriter``).
        arango: An Arango writer (``ReleaseArangoWriter``).
        state_dir: The install's state directory.
        work_dir: Where diffs are downloaded; each is removed once applied.

    Returns:
        How many diffs were applied.

    Holds the install lock for the whole chain; an add or an update that already holds it
    takes it again re-entrantly.

    Raises:
        InstallBusy: Another change holds the install lock; nothing was read or written.
        ReleaseNotHeld: The state does not hold ``release``.
        ManifestError: A diff's asset name is not a plain file name (nothing is downloaded).
        ChainGapError: A diff's ``prev_sha`` is not the release's current cursor.
        ChecksumError: A download does not match its sha256.
        RecordError: A bundle is malformed or belongs to another release (nothing of it is
            written).
    """
    with install_lock(state_dir):
        return _apply_chain_locked(
            release,
            diffs,
            client=client,
            qdrant=qdrant,
            arango=arango,
            state_dir=state_dir,
            work_dir=work_dir,
        )


def _apply_chain_locked(release, diffs, *, client, qdrant, arango, state_dir, work_dir) -> int:
    """``apply_chain``, with the install lock held."""
    current = state_mod.load(state_dir)
    if current is None or release not in current.held:
        raise ReleaseNotHeld(release)
    cursor = current.held[release].cursor
    for diff in diffs:  # every name, before the first download
        asset_path(work_dir, diff["asset"])
    applied = 0
    for diff in diffs:
        if diff["prev_sha"] != cursor:
            raise ChainGapError(
                f"release {release!r}: diff {diff['head_sha']} follows {diff['prev_sha']}, "
                f"but the cursor is {cursor}"
            )
        dest = asset_path(work_dir, diff["asset"])
        dest.parent.mkdir(parents=True, exist_ok=True)
        client.download_asset(client.diffs_tag, diff["asset"], dest, diff["sha256"])
        apply_release_diff(partial(bundle.read_bundle, dest), release, qdrant, arango)
        latest = state_mod.load(state_dir)
        if latest is None or release not in latest.held:
            raise ReleaseNotHeld(release)
        latest.held[release].cursor = cursor = diff["head_sha"]
        state_mod.save(state_dir, latest)
        discard(dest)
        applied += 1
    return applied
