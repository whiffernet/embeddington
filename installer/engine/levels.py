"""Change levels and how each one is routed for a given caller.

Three levels describe how much care a change needs. ``route`` turns a level plus who is
asking (a person at a terminal, an unattended run, ``--yes``) into what happens next.
"""

import sys
from enum import StrEnum


class Level(StrEnum):
    """How much confirmation a change needs."""

    JUST_DO_IT = "just-do-it"
    PREVIEW_FIRST = "preview-first"
    TYPE_TO_CONFIRM = "type-to-confirm"


class Route(StrEnum):
    """What happens to a change once its level and caller are known."""

    APPLY = "apply"
    CONFIRM = "confirm"
    QUEUE = "queue"
    TYPED = "typed"
    REFUSE = "refuse"


def route(level, *, interactive, assume_yes, override=False):
    """Decide what happens to a change.

    Just-do-it changes always apply. Preview-first changes ask when a person is at a
    terminal and ``--yes`` is not given; otherwise they wait in Pending. Type-to-confirm
    changes need a typed word from a person, and only a named override flag lets an
    unattended ``--yes`` run perform them.

    Args:
        level: The change's Level.
        interactive: True when a person can answer a prompt.
        assume_yes: True under ``--yes`` / ``EMBEDDINGTON_YES=1``.
        override: True when the change's own named flag (for example
            ``--really-delete-data``) was given.

    Returns:
        The Route to follow.
    """
    if level is Level.JUST_DO_IT:
        return Route.APPLY
    if level is Level.PREVIEW_FIRST:
        return Route.CONFIRM if interactive and not assume_yes else Route.QUEUE
    if interactive and not assume_yes:
        return Route.TYPED
    return Route.APPLY if assume_yes and override else Route.REFUSE


# The app sets this for the runs it starts: they have no terminal, and yet a person started them.
ACTOR_VAR = "EMBEDDINGTON_ACTOR"
ACTOR_APP = "app"


def actor(env, *, interactive):
    """Name who is running this, for logs and messages. It gives nobody more rights.

    An update also goes by it: only a run of "you" forgets the files that a stopped update may
    have left cut off, once it has named them (`halfway.settle`), and only such a run downloads a
    release again whose data is gone from the stores, unless it is a repair
    (`installer.cli._may_refill`).

    Args:
        env: Environment mapping.
        interactive: True when a person is at a terminal.

    Returns:
        "Claude Code" inside Claude Code's shell, else "you" (at a terminal, or in the app)
        or "an unattended run".
    """
    if env.get("CLAUDECODE") == "1":
        return "Claude Code"
    return "you" if interactive or env.get(ACTOR_VAR) == ACTOR_APP else "an unattended run"


def is_interactive(stdin=None, stdout=None):
    """True when both stdin and stdout are terminals.

    Args:
        stdin: Input stream (default sys.stdin).
        stdout: Output stream (default sys.stdout).

    Returns:
        Whether a person could be answering prompts.
    """
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    try:
        return bool(stdin.isatty() and stdout.isatty())
    except (AttributeError, ValueError):
        return False
