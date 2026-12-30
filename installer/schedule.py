"""One door for reading the nightly schedule, whichever of the two schedulers holds it.

A Mac can have our launchd agent (`installer.launchd`) or, from before that existed, our
crontab line (`installer.cron`). Linux and WSL2 only ever have the line, and nothing here
looks for an agent there. Everything here reads; nothing changes a schedule.

``platform`` is "darwin", "linux" or "wsl2" (from an EngineContext) or a `sys.platform`
name; None means `sys.platform`. ``home`` is the user's home directory (None: Path.home()).
"""

import sys

from installer import cron, launchd


def _is_mac(platform):
    return (sys.platform if platform is None else platform) == "darwin"


def _has_agent(platform, home):
    return _is_mac(platform) and launchd.present(home)


def scheduler(run, *, platform=None, home=None):
    """What runs the nightly update now. Never raises.

    With both on a Mac the answer is the agent: it is what a Mac should have.

    Args:
        run: runner.run-compatible callable, to read the crontab.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).

    Returns:
        "launchd", "cron", or None when nothing is scheduled.
    """
    if _has_agent(platform, home):
        return "launchd"
    return "cron" if cron.cron_line_present(run) else None


def present(run, *, platform=None, home=None):
    """True when a nightly update is scheduled. Never raises.

    Args:
        run: runner.run-compatible callable, to read the crontab.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).

    Returns:
        True for a Mac's agent or our crontab line, and elsewhere for the line.
    """
    return scheduler(run, platform=platform, home=home) is not None


def installed_time(run, *, platform=None, home=None):
    """The time of day the nightly update runs, as ``"HH:MM"``. Never raises.

    An agent's time comes first. When it can't be read the answer is None, never the
    crontab's time.

    Args:
        run: runner.run-compatible callable, to read the crontab.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).

    Returns:
        Zero-padded 24-hour ``"HH:MM"``, or None when it isn't known.
    """
    if _has_agent(platform, home):
        return launchd.installed_time(home)
    return cron.installed_time(run)


def on_cron_on_a_mac(run, *, platform=None, home=None):
    """True when a Mac still has our crontab line, so a move to launchd is due.

    Args:
        run: runner.run-compatible callable, to read the crontab.
        platform: See the module docstring.
        home: Taken like the other readers; an agent beside the line changes nothing.

    Returns:
        True only on a Mac whose crontab has our line.
    """
    return _is_mac(platform) and cron.cron_line_present(run)


def missing(platform):
    """How to say that no nightly update is scheduled.

    Args:
        platform: See the module docstring.

    Returns:
        ``"this Mac has no nightly update"`` or ``"your crontab has no embeddington line"``.
    """
    if _is_mac(platform):
        return "this Mac has no nightly update"
    return "your crontab has no embeddington line"


def place(name):
    """Where the schedule lives, in words that fit after "from" or "in".

    Args:
        name: "launchd" or "cron", as `scheduler` answers.

    Returns:
        ``"a launchd agent"`` or ``"your crontab"``.
    """
    return "a launchd agent" if name == "launchd" else "your crontab"
