"""The multi-release engine's own errors.

Each names the release it is about. Messages carry no password, no URL and no document text:
a failed check names the check and a count, nothing more.
"""

from embeddington.errors import EmbeddingtonError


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
