"""The releases a fresh install chose and has not added yet (R84).

A fresh install records the names it still has to add before its first add, and again after
each one, in ``<state>/releases/install-pending.json``. A run that is interrupted (Ctrl-C, a
sleep, a timeout during a long download) leaves the record behind, so the next run, by any
route, adds the rest the way the fresh install would have, without asking again and without
a proposal. The record is removed once every name on it is held; ``embeddington releases
drop`` of a name still on it takes the name off.

The file is ``{"schema": 1, "releases": [names]}``. A record that can't be read counts as
empty: it only ever saves a person from choosing again.
"""

import json
from pathlib import Path

from installer.engine.files import write_private

FILE_NAME = "install-pending.json"


def path(state_dir):
    """Return ``<state>/releases/install-pending.json``."""
    return Path(state_dir) / "releases" / FILE_NAME


def read(state_dir):
    """The release names still to add, in the order they were chosen.

    Args:
        state_dir: The install's state directory.

    Returns:
        The names; empty when there is no record, or it can't be read. A name that is not a
        valid release name is left out.
    """
    from installer.engine.release_cards import is_release_name

    try:
        doc = json.loads(path(state_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    names = doc.get("releases") if isinstance(doc, dict) else None
    if not isinstance(names, list):
        return []
    return [n for n in dict.fromkeys(names) if isinstance(n, str) and is_release_name(n)]


def write(state_dir, names):
    """Record ``names`` as still to add; no names removes the record.

    Args:
        state_dir: The install's state directory.
        names: The release names, in order.

    Raises:
        OSError: The record could not be written or removed.
    """
    names = list(dict.fromkeys(names))
    if not names:
        path(state_dir).unlink(missing_ok=True)
        return
    write_private(path(state_dir), json.dumps({"schema": 1, "releases": names}) + "\n")


def remove(state_dir, name):
    """Take ``name`` off the record.

    Args:
        state_dir: The install's state directory.
        name: The release.

    Returns:
        True when it was on the record (and now isn't).

    Raises:
        OSError: The record could not be rewritten.
    """
    names = read(state_dir)
    if name not in names:
        return False
    write(state_dir, [n for n in names if n != name])
    return True
