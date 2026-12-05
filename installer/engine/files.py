"""Private, atomic writes for the engine's state files (pending entries, the errors journal).

A reader never sees a half-written file, and the result is readable by its owner only:
these files can hold container log tails and change previews that name the user's files.
"""

import os
import tempfile
from pathlib import Path


def write_private(path, text):
    """Replace ``path`` with ``text`` atomically, leaving it mode 0600.

    The text goes to a temporary file in the same directory, which is fsynced, set to
    0600 and renamed over the target. On any failure the temporary file is removed and
    the original, if there was one, is left as it was.

    Args:
        path: The file to write. Its parent directory is created when missing.
        text: The complete new contents (UTF-8).

    Raises:
        OSError: When the directory or the file cannot be written.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
