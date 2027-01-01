"""The offers a person said no to, so that no unattended run makes them again (issue 246).

An unattended run leaves the changes it can't make itself waiting for a person. Someone who
already turned one down (a release they left out of the install or dropped, the PATH line, an
offer they rejected in Pending) must not find it waiting again after every update. The run's
queue asks here first; a change the person asks for themselves is never held back by it.

The file is ``<state>/declined.json``: ``{"schema": 1, "declined": [{"kind": ..., "params":
{...}}]}``, with a change kind and its params as the queue would propose them. Whether the
nightly update runs isn't in it: that "no" is the setting ``updates.enabled``. A no to moving
it from cron to the system's own scheduler is.

Nothing here raises. A record that can't be read or written only means being asked again.
"""

import json
from pathlib import Path

from installer.engine.files import write_private

FILE_NAME = "declined.json"
# The changes whose rejection lasts: having this release, or this line, or which scheduler
# runs the updates. For any other change it stands only until what the change is about looks
# different (``pending.propose``):
# a repair turned down last month is worth asking about when something else is broken.
LASTING = frozenset({"release-add", "release-drop", "path-entry", "schedule-move"})


def path(state_dir):
    """Return ``<state>/declined.json``."""
    return Path(state_dir) / FILE_NAME


def _read(state_dir):
    """``[(kind, params)]`` on record; empty when there is none, or it can't be read."""
    try:
        doc = json.loads(path(state_dir).read_text(encoding="utf-8"))
        rows = doc["declined"]
        return [(row["kind"], row["params"]) for row in rows]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _write(state_dir, offers):
    doc = {"schema": 1, "declined": [{"kind": k, "params": p} for k, p in offers]}
    try:
        write_private(path(state_dir), json.dumps(doc) + "\n")
    except OSError:
        pass


def stands(state_dir, kind, params):
    """Whether a person said no to this change and hasn't asked for it since.

    Args:
        state_dir: The install's state directory.
        kind: The change kind, such as ``"release-add"``.
        params: The change's params, such as ``{"release": "brazil"}``.

    Returns:
        True when the "no" is on record.
    """
    return (kind, params) in _read(state_dir)


def said_no(state_dir, kind, *params):
    """Record a person's "no" to a change of ``kind``, once for each of ``params``.

    Args:
        state_dir: The install's state directory.
        kind: The change kind.
        *params: The params of each change turned down (``{}`` for a kind that takes none).
    """
    before = _read(state_dir)
    new = [(kind, p) for p in params if (kind, p) not in before]
    if new:
        _write(state_dir, before + new)


def said_yes(state_dir, kind, *params):
    """End the "no" to each of these changes: the person made it, or asked for it.

    Args:
        state_dir: The install's state directory.
        kind: The change kind.
        *params: The params of each change.
    """
    before = _read(state_dir)
    rest = [offer for offer in before if offer not in [(kind, p) for p in params]]
    if rest != before:
        _write(state_dir, rest)
