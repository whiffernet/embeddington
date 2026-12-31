"""One door for the nightly schedule, whichever of the two schedulers holds it.

A Mac can have our launchd agent (`installer.launchd`) or, from before that existed, our
crontab line (`installer.cron`). Linux and WSL2 only ever have the line, and nothing here
looks for an agent there. A Mac is turned on with the agent alone, and its cron line goes.

``platform`` is "darwin", "linux" or "wsl2" (from an EngineContext) or a `sys.platform`
name; None means `sys.platform`. ``home`` is the user's home directory (None: Path.home()).
"""

import sys

from installer import cron, launchd, ui
from installer.errors import SetupError
from installer.runner import TimeoutExpired

NEXT_LOGIN = "They start the next time you log in on this Mac's desktop."
# The agent's file as a preview names it, whoever's home it is.
AGENT_PATH = f"~/Library/LaunchAgents/{launchd.LABEL}.plist"
_REMOVE_LINE = "Remove the embeddington line yourself with `crontab -e`."
_LINE_THERE = "The embeddington line in your crontab is still there."
_TURN_ON = launchd.TURN_ON
LINE_MAY_RUN = (
    "Your crontab couldn't be read, so an embeddington line in it may still run: look with "
    "`crontab -e`."
)
# What only the person can know on a Mac where nothing may read the crontab, and what a wrong
# answer does. Turning the agent on there needs their yes to it.
UNREAD_RISK = (
    "Your crontab couldn't be read. If an old embeddington line is in it, the update runs twice "
    "every night. A Mac that had no embeddington before this install has none. If you aren't "
    "sure, give your terminal app Full Disk Access and try again."
)
_VOUCH = (
    "On a Mac where `crontab` isn't allowed, `embeddington settings set updates.enabled on` "
    "still turns the nightly update on, once you say that no old line is in it."
)
NO_LINE_QUESTION = "Turn the nightly update on, because there is no such line?"
_NOR_THE_LINE = "Your crontab couldn't be changed either: look with `crontab -e`."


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
    """True when a Mac still has our crontab line.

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


def line_time(run):
    """The time of day the crontab line runs, whatever else is scheduled. Never raises.

    Args:
        run: runner.run-compatible callable.

    Returns:
        ``"HH:MM"``, or None without a line that has one plain time.
    """
    return cron.installed_time(run)


def crontab_unreadable(run):
    """True when `crontab -l` fails, so that nobody can say whether our line is there.

    Args:
        run: runner.run-compatible callable.

    Returns:
        False for a crontab that was read, an empty one and a missing `crontab` command.
    """
    try:
        cron.read_crontab(run)
    except SetupError:
        return True
    return False


def desktop_login(run):
    """True while someone is logged in on the Mac's desktop, so an agent can be loaded now.

    Args:
        run: runner.run-compatible callable.

    Returns:
        `launchd.desktop_login`'s answer.
    """
    return launchd.desktop_login(run)


def agent_command(repo_root, *, time, which=None, env=None, home=None):
    """The shell command a Mac's agent runs.

    Args:
        repo_root: the clone root the job cd's into.
        time: The daily run time as ``"HH:MM"``.
        which: shutil.which-compatible; injected in tests.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        The command ``/bin/sh -c`` gets.
    """
    job = launchd.agent(repo_root, which=which, time=time, env=env, home=home)
    return job["ProgramArguments"][2]


def check_takeover(run):
    """Whether a Mac has our crontab line, after checking that launchd can take it over.

    A Mac used only over SSH has a working cron job; an agent there would wait for a login
    that may never come.

    Args:
        run: runner.run-compatible callable.

    Returns:
        True when the line is there.

    Raises:
        SetupError: EMB-62 when the crontab can't be read, or has the line while nobody is
            logged in on the desktop.
    """
    line = _line_there(run)
    _need_login_for(run, line)
    return line


def _need_login_for(run, line):
    """Raise EMB-62 for a ``line`` to take over while nobody is logged in on the desktop."""
    if line and not desktop_login(run):
        raise SetupError(
            "EMB-62",
            "macOS's scheduler can only take over while someone is logged in on this Mac's "
            "desktop, so nothing was changed and your crontab line is still there.",
            f"Log in on the Mac's desktop, then run `{_TURN_ON}` there.",
            fix_command=_TURN_ON,
        )


def _also(err, sentence):
    """``err`` with one more sentence about what is scheduled."""
    return SetupError(
        err.code,
        f"{err.friendly} {sentence}",
        err.fix,
        fix_command=err.fix_command,
        evidence=err.evidence,
    )


def _may_vouch(err):
    """``err`` for an unreadable crontab, with the way that needs none."""
    return SetupError(err.code, err.friendly, f"{err.fix} {_VOUCH}", evidence=err.evidence)


def _line_there(run):
    """Whether a Mac's crontab has our line, read so that an unreadable one stops the change."""
    text = cron.read_crontab(run)
    return bool(text) and cron.has_live_line(text)


def install(
    run,
    repo_root,
    *,
    time,
    which=None,
    platform=None,
    env=None,
    home=None,
    no_line=False,
):
    """Turn the nightly update on, without asking anything.

    A Mac gets the agent, and only then loses its crontab line, so that a failure on the
    way leaves something running.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the job cd's into.
        time: The daily run time as ``"HH:MM"``.
        which: shutil.which-compatible; injected in tests.
        platform: See the module docstring.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).
        no_line: A person saw `UNREAD_RISK` and said yes, so a Mac's crontab that can't be
            read doesn't stop this. One that can be read is still gone by.

    Returns:
        "installed"; elsewhere than on a Mac also "installed-cron-down"; on a Mac where
        nobody is logged in on the desktop "installed-next-login".

    Raises:
        SetupError: EMB-62. The message says what is scheduled afterwards.
        ValueError: When ``time`` isn't a 24-hour time.
    """
    if not _is_mac(platform):
        return cron.install_cron_line(
            run,
            repo_root,
            time=time,
            which=which,
            platform=platform,
            env=env,
            home=home,
        )
    try:
        line = _line_there(run)
    except SetupError as err:
        if not no_line:
            raise _may_vouch(err) from err
        line = False
    _need_login_for(run, line)
    had_agent = launchd.present(home)
    try:
        outcome = launchd.install(run, repo_root, time=time, which=which, env=env, home=home)
    except SetupError as err:
        if line:
            raise _also(err, _LINE_THERE) from err
        raise
    if line:
        try:
            cron.remove_cron_lines(run)
        except SetupError as err:
            raise _line_stayed(run, time, had_agent, home, err) from err
    return outcome


def _line_stayed(run, time, had_agent, home, err):
    """The error for a crontab line that couldn't go; a new agent is taken away first."""
    if had_agent:
        said = (
            f"Both are set up now: the launchd agent, at {time}, and the embeddington line in "
            "your crontab, which couldn't be removed."
        )
        return SetupError("EMB-62", said, _REMOVE_LINE, evidence=err.evidence)
    try:
        launchd.remove(run, home=home)
    except SetupError as stuck:
        path = launchd.agent_path(home)
        said = (
            "Your crontab couldn't be changed, so your crontab line is as it was, and the new "
            f"launchd agent couldn't be taken away: {path} is still there, so macOS may run the "
            "update too."
        )
        return SetupError(
            "EMB-62", said, stuck.fix, fix_command=stuck.fix_command, evidence=err.evidence
        )
    return SetupError(
        "EMB-62",
        "Your crontab couldn't be changed, so the nightly schedule wasn't changed and your "
        "crontab line is as it was.",
        "See that `crontab -e` can save (on macOS the Terminal app may need Full Disk Access), "
        "then try again.",
        evidence=err.evidence,
    )


def remove(run, *, platform=None, home=None):
    """Turn the nightly update off: on a Mac the agent first, then a crontab line.

    A crontab line goes even when the agent can't be removed.

    Args:
        run: runner.run-compatible callable.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).

    Returns:
        "removed", or "absent" when there was nothing to remove.

    Raises:
        SetupError: EMB-62. The message says what is left.
    """
    if not _is_mac(platform):
        return cron.remove_cron_lines(run)
    try:
        agent = launchd.remove(run, home=home)
    except SetupError as err:
        try:
            line = cron.remove_cron_lines(run)
        except SetupError:
            raise _also(err, _NOR_THE_LINE) from err
        if line == "removed":
            raise _also(err, "The embeddington line in your crontab was removed.") from err
        raise
    try:
        line = cron.remove_cron_lines(run)
    except SetupError as err:
        if agent == "absent":
            raise
        raise SetupError(
            "EMB-62",
            "The launchd agent is gone, but your crontab couldn't be checked and cleared, so "
            "an embeddington line in it would still run the update.",
            "Look with `crontab -e` and remove any embeddington line.",
            evidence=err.evidence,
        ) from err
    return "removed" if "removed" in (agent, line) else "absent"


def turn_off(run, *, platform=None, home=None):
    """`remove` for a person's "off", which a Mac's unreadable crontab doesn't stop.

    Where an administrator doesn't allow `crontab`, no "off" could ever be carried out.

    Args:
        run: runner.run-compatible callable.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).

    Returns:
        `remove`'s outcome, or "unread" for a Mac whose crontab can't be read: any agent is
        gone, and nobody knows about a line (`LINE_MAY_RUN`).

    Raises:
        SetupError: EMB-62, as `remove` does: an agent that can't be removed, or a crontab
            that can be read and not written.
    """
    if not (_is_mac(platform) and crontab_unreadable(run)):
        return remove(run, platform=platform, home=home)
    try:
        launchd.remove(run, home=home)
    except SetupError as err:
        raise _also(err, _NOR_THE_LINE) from err
    return "unread"


def _set_line_time(run, repo_root, time, *, which, env, home):
    outcome = cron.refresh_cron_line(
        run, repo_root, time=time, which=which, strict=True, env=env, home=home
    )
    if outcome == "failed":
        raise SetupError(
            "EMB-62",
            "Couldn't write the crontab, so the update time wasn't changed.",
            "Change the time yourself with `crontab -e`, or try again.",
        )
    return outcome


def set_time(run, repo_root, time, *, which=None, platform=None, env=None, home=None):
    """Give the schedule that is there a new time; with none, do nothing.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the job cd's into.
        time: The new ``"HH:MM"``.
        which: shutil.which-compatible; injected in tests.
        platform: See the module docstring.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        "refreshed", "unchanged", or "absent" when nothing is scheduled.

    Raises:
        SetupError: EMB-62. On a Mac with both, the message says when only the agent has
            the new time.
    """
    kw = {"which": which, "env": env, "home": home}
    if not _is_mac(platform):
        return _set_line_time(run, repo_root, time, **kw)
    try:
        line = _line_there(run)
    except TimeoutExpired:
        raise  # it may be there, and would keep the old time beside the agent's new one
    except SetupError as err:
        if not launchd.present(home):
            raise _may_vouch(err) from err
        line = False  # as in `refresh`
    try:
        agent = launchd.refresh(run, repo_root, time=time, strict=True, **kw)
    except SetupError as err:
        if line:
            raise _also(err, _LINE_THERE) from err
        raise
    if not line:
        return agent
    try:
        outcome = _set_line_time(run, repo_root, time, **kw)
    except SetupError as err:
        if agent == "absent":
            raise
        raise SetupError(
            "EMB-62",
            f"The launchd agent runs at {time}, but your crontab couldn't be changed, so the "
            "embeddington line there keeps its old time.",
            _REMOVE_LINE,
            evidence=err.evidence,
        ) from err
    return "refreshed" if "refreshed" in (agent, outcome) else outcome


def _line_kept():
    """The error for a Mac's crontab line that couldn't be written anew."""
    return SetupError(
        "EMB-62",
        "Couldn't write the crontab, so your crontab line is as it was. It may still name an "
        "old folder or container runtime.",
        "See that `crontab -e` can save (on macOS the Terminal app may need Full Disk "
        "Access), then try again.",
    )


def refresh(console, run, repo_root, *, which=None, platform=None, env=None, home=None):
    """Renew what is scheduled, so that it points at this clone and runtime. Never raises.

    On a Mac the agent and a crontab line are each renewed when they are there, and a
    failure is shown. Beside an agent a crontab that can't be read is no failure, or every
    update would fail on a Mac that doesn't allow `crontab`. A line can still be in it (one
    written by hand, or one that couldn't be removed), so `LINE_MAY_RUN` is shown when the agent
    changed. Elsewhere it is the crontab line alone, silently.

    Args:
        console: rich Console.
        run: runner.run-compatible callable.
        repo_root: the clone root the job cd's into.
        which: shutil.which-compatible; injected in tests.
        platform: See the module docstring.
        env: Environment mapping the state folder and launchd's job name are read from
            (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        "refreshed", "unchanged", "absent" or "failed".
    """
    kw = {"which": which, "env": env, "home": home}
    if not _is_mac(platform):
        return cron.refresh_cron_line(run, repo_root, **kw)
    agent = line = "failed"
    agent_error = line_error = None
    try:
        agent = launchd.refresh(run, repo_root, strict=True, **kw)
    except SetupError as err:
        agent_error = err
    try:
        line = cron.refresh_cron_line(run, repo_root, strict=True, **kw)
        if line == "failed":
            line_error = _line_kept()
    except SetupError as err:
        if agent in ("refreshed", "unchanged") and crontab_unreadable(run):
            line = "absent"
            if agent == "refreshed":
                console.print(LINE_MAY_RUN)
        else:
            line_error = err
    if agent_error:
        if line in ("refreshed", "unchanged"):
            agent_error = _also(agent_error, _LINE_THERE)
        ui.show_error(console, agent_error)
    if line_error:
        if agent == "refreshed":
            line_error = _also(line_error, "The launchd agent was renewed.")
        ui.show_error(console, line_error)
    for outcome in ("failed", "refreshed", "unchanged"):
        if outcome in (agent, line):
            return outcome
    return "absent"


def offer(
    console,
    run,
    repo_root,
    *,
    assume_yes,
    input_fn=input,
    platform=None,
    default=True,
    env=None,
    home=None,
    person=False,
):
    """Offer to turn the nightly update on; return the outcome. Never raises.

    A Mac that has our agent or our crontab line isn't asked, attended or not: what is there
    is renewed (`refresh`). A line becomes an agent only through a change the person approves.

    Args:
        console: rich Console.
        run: runner.run-compatible callable.
        repo_root: the clone root the job cd's into.
        assume_yes: unattended: no prompt, and nothing new is turned on.
        input_fn: prompt reader.
        platform: See the module docstring.
        default: What Enter answers (False for someone who turned the updates off).
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).
        person: True when a person answers in a terminal. Only they can say that there is no
            line in a Mac's crontab that can't be read; `UNREAD_RISK` comes with that question.

    Returns:
        `cron.install_cron`'s outcomes; on a Mac also "installed-next-login", and `refresh`'s
        for a schedule that was there. On a Mac whose crontab can't be read a yes fails and
        shows why, unless a person then says that no line is in it; a no counts, and says that
        a line may still run.
    """
    if not _is_mac(platform):
        return cron.install_cron(
            console,
            run,
            repo_root,
            assume_yes=assume_yes,
            input_fn=input_fn,
            platform=platform,
            default=default,
            env=env,
            home=home,
        )
    line = unread = False
    try:
        line = _line_there(run)
    except SetupError:
        unread = True
    if line or launchd.present(home):
        return refresh(console, run, repo_root, platform=platform, env=env, home=home)
    if assume_yes:
        return "skipped-unattended"
    try:
        if not ui.confirm(console, cron.OFFER_QUESTION, default=default, input_fn=input_fn):
            if unread:
                console.print(LINE_MAY_RUN)
            return "declined"
        no_line = False
        if unread and person:
            console.print(UNREAD_RISK)
            no_line = ui.confirm(console, NO_LINE_QUESTION, default=False, input_fn=input_fn)
        return install(
            run,
            repo_root,
            time=cron.DEFAULT_TIME,
            platform=platform,
            env=env,
            home=home,
            no_line=no_line,
        )
    except SetupError as err:
        ui.show_error(console, err)
        return "failed"
