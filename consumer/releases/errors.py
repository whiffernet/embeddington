"""The multi-release engine's own errors.

Each names the release it is about. Messages carry no password, no URL and no document text:
a failed check names the check and a count, nothing more.
"""

import re

from consumer.releases.index import human_size
from embeddington.errors import EmbeddingtonError, ManifestError

# The userinfo of a URL (``user:password@`` or ``token@``), straight after its ``://``.
_USERINFO = re.compile(r"(?<=://)[^/\s@]+@")
MESSAGE_LIMIT = 300  # characters of an error's text kept in a record or a warning


def error_text(exc: BaseException, *, limit: int = MESSAGE_LIMIT) -> str:
    """One short line saying what ``exc`` says, safe to keep in a state file or show.

    The engine's own messages carry no password, but a store client's or a server's reply can
    quote a URL with credentials, so every recorded message goes through here: each URL's
    ``user:password@`` becomes ``***@``, line breaks and runs of spaces become one space, and
    text past ``limit`` characters is cut with an ellipsis.

    Args:
        exc: The error.
        limit: The most characters kept.

    Returns:
        The line.
    """
    text = " ".join(_USERINFO.sub("***@", str(exc)).split())
    return text if len(text) <= limit else text[: limit - 1] + "\u2026"


class ReleaseNotOffered(EmbeddingtonError):
    """The release index does not offer this release."""

    def __init__(self, release: str):
        self.release = release
        super().__init__(f"release {release!r} is not offered by the release index")


class LastReleaseRefused(EmbeddingtonError):
    """Dropping this release would leave the install holding none."""

    def __init__(self, release: str):
        self.release = release
        super().__init__(
            f"refusing to drop release {release!r}: it is the only release this install holds"
        )


class ReleaseCheckFailed(EmbeddingtonError):
    """A release's data failed a check, so nothing of it was written.

    Attributes:
        release: The release that failed.
        detail: A short sentence naming the check and a count, for example
            "3 staged entities belong to another release".
    """

    def __init__(self, release: str, detail: str):
        self.release = release
        self.detail = detail
        super().__init__(f"release {release!r} failed a check: {detail}")


class ReleaseStateError(ManifestError):
    """The install's release state file is damaged: unreadable, not JSON, or not valid.

    A ``ManifestError``, so every caller that already handles one still does; its own class
    lets a caller say "your state file is damaged" rather than "the feed is bad".
    """


class NotEnoughDisk(EmbeddingtonError):
    """The disk an add downloads and stages on has less free space than the add needs.

    Attributes:
        needed: Bytes the add needs: the release's baseline download plus its disk estimate.
        free: Bytes free when the add checked.
    """

    def __init__(self, needed: int, free: int):
        self.needed = needed
        self.free = free
        super().__init__(
            f"not enough free disk space to add this release: it needs about "
            f"{human_size(needed)} and {human_size(free)} is free"
        )


class DiskFull(EmbeddingtonError):
    """The disk filled up while a file was being written (``ENOSPC``).

    Raised in place of the ``OSError`` (kept as its cause), once the unfinished file has been
    removed. A drop raises it while it writes its journal, before it changes anything.

    Attributes:
        what: The file being written, in words ("the drop's journal").
        folder: The folder it was being written in.
    """

    def __init__(self, what: str, folder):
        self.what = what
        self.folder = folder
        super().__init__(f"the disk filled up while writing {what}")


class LegacyInstall(EmbeddingtonError):
    """The stores hold data from the single-release feed and the install has no release state."""

    def __init__(self):
        super().__init__(
            "this install holds data from the single-release feed and has no release state; "
            "migrate it to per-release feeds first"
        )


class UnfinishedAdd(EmbeddingtonError):
    """An earlier add of another release stopped part way, and its data is in the stores.

    The install has no release state yet, so nothing else may be added until that add is
    finished: adding the same release again removes its partial data and completes it.

    Attributes:
        release: The release whose add did not finish.
    """

    def __init__(self, name: str):
        self.release = name
        super().__init__(
            f"the add of release {name!r} did not finish and its data is in the stores; "
            f"add {name!r} again to finish it"
        )


class ReleaseEmptied(EmbeddingtonError):
    """A release this install holds is gone from the stores, and this run doesn't fill it.

    Attributes:
        release: The release.
        offered: Whether the release index still offers it, so that it can be downloaded again.
        only: Whether it is the only release the install holds, which can't be dropped.
    """

    def __init__(self, release: str, *, offered: bool, only: bool = False):
        self.release = release
        self.offered = offered
        self.only = only
        text = f"the data of release {release!r} is gone from the stores"
        if not offered:
            text += ", and the release index no longer offers it"
        super().__init__(text)


class StoreNotReady(EmbeddingtonError):
    """A store couldn't say whether it holds a release, so nothing was changed for that release.

    It is raised before anything is downloaded or written. The store may be starting still, so
    trying again in a moment can be enough.

    Attributes:
        cause: What the store's client raised.
    """

    def __init__(self, cause: BaseException):
        self.cause = cause
        super().__init__(f"{type(cause).__name__}: {error_text(cause)}")


class ReleaseNotHeld(EmbeddingtonError):
    """This install does not hold the release."""

    def __init__(self, release: str):
        self.release = release
        super().__init__(f"release {release!r} is not held by this install")


class InstallBusy(EmbeddingtonError):
    """Another change is running on this install, so this one did not start.

    The message carries no path, process id or user name.
    """

    def __init__(self) -> None:
        super().__init__(
            "another embeddington change is running on this install; try again when it finishes"
        )


class MigrateRefused(EmbeddingtonError):
    """A migrate did not start, and nothing was read beyond the state and the store counts.

    Attributes:
        detail: Why, for example "this install already holds releases".
    """

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(f"cannot migrate this install: {detail}")


class BackupCheckFailed(EmbeddingtonError):
    """The backup taken before a migrate did not check out, so the migrate stopped.

    Nothing was changed: the stores, the legacy cursor and the state are as they were, and the
    unfinished backup was removed.

    Attributes:
        detail: The check that failed, for example "entities_v3 holds 3 documents but the
            dump has 2".
    """

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(
            f"the backup taken before the migrate did not check out ({detail}); nothing was changed"
        )


class MigrateIncomplete(EmbeddingtonError):
    """A migrate stopped after its backup: while wiping the single-release data, or in an add.

    The release state keeps every release added so far. Running the migrate again resumes it
    (only the releases not yet held are added); undoing it puts the single-release install
    back from its backup. The failure itself is the exception's ``__cause__``.

    Attributes:
        release: The release whose add failed, or None when the wipe failed.
        held: The releases the install holds now, by name.
    """

    def __init__(self, release: str | None, held: list[str]):
        self.release = release
        self.held = list(held)
        done = ", ".join(repr(name) for name in self.held) or "none"
        step = (
            "removing the single-release data" if release is None else f"adding release {release!r}"
        )
        super().__init__(
            f"the migrate stopped while {step} (releases added so far: {done}); run the "
            "migrate again to finish it, or undo it to go back to the single-release install"
        )


class UndoRefused(EmbeddingtonError):
    """An undo of a migrate did not start; nothing was changed.

    Attributes:
        detail: Why, for example "its backup migrate-... is gone".
    """

    def __init__(self, detail: str):
        self.detail = detail
        super().__init__(f"cannot undo the migrate: {detail}")


class UndoIncomplete(EmbeddingtonError):
    """An undo of a migrate restored the backup, but the stores do not match it, or it stopped.

    The backup and the release state are kept, so the undo can be run again. When the undo
    stopped on an error, that error is the exception's ``__cause__``.

    Attributes:
        backup: The backup's folder name.
        detail: What did not match, or what stopped it.
    """

    def __init__(self, backup: str, detail: str):
        self.backup = backup
        self.detail = detail
        super().__init__(
            f"the undo is incomplete ({detail}); the backup {backup} and the release state "
            "are kept, so the undo can be run again"
        )


class MigrateUnfinished(EmbeddingtonError):
    """A change was refused because an earlier migrate of this install did not finish.

    Until it finishes, the stores may still hold the single-release data, so only the migrate
    itself (resumed) or its undo may change them. Nothing was read or written.
    """

    message = "an earlier migrate did not finish; run migrate again to finish it, or undo it"

    def __init__(self):
        super().__init__(self.message)


class UndoUnfinished(MigrateUnfinished):
    """A change was refused because an earlier undo of a migrate did not finish.

    The stores are part way back to the single-release install, so nothing but the undo, run
    again, may change them: not the migrate, an add, an update, a drop or a prune. Nothing was
    read or written.
    """

    message = "an earlier undo did not finish; run undo again"


class MigratedInstall(EmbeddingtonError):
    """The single-release updater was refused: this install holds per-release data.

    Its stores are kept by the per-release engine now; a single-release update would restore
    its own baseline over them. Nothing was read or written.
    """

    def __init__(self):
        super().__init__("this install holds per-release data; use the per-release update")
