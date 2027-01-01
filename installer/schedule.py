"""One door for the nightly schedule, whichever scheduler holds it.

A Mac can have our launchd agent (`installer.launchd`), and WSL2 our task in Windows' Task
Scheduler (`installer.windows_task`). Either can have our crontab line (`installer.cron`) instead
or as well, from before those existed. Turning it on makes the agent or the task, and then the
line goes. Linux only ever has the line, and so has a WSL2 from which no Windows program can be
started: there every answer, message and change is as on Linux.

``platform`` is "darwin", "linux" or "wsl2" (from an EngineContext) or a `sys.platform`
name; None means `sys.platform`. ``home`` is the user's home directory (None: Path.home()).
``env`` is the environment the WSL distribution is read from too (None: os.environ).

Nothing here hides that Windows or the crontab gave no answer. The readers count such a one as
without a schedule, so whoever changes something on that ground asks `unknown` first. A Windows
that didn't answer in time counts as one that refuses, everywhere. Only the crontab's time limit
is let through, as `runner.TimeoutExpired`.
"""

import sys

from installer import cron, launchd, ui, windows_task
from installer.errors import Evidence, NotAsShown, SetupError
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
TASK_MAY_RUN = (
    f"{windows_task.WHERE} gave no answer, so an embeddington task in it may still run too, in an "
    "old folder perhaps: look in Task Scheduler in Windows."
)
TASK_OLD_TIME = (
    f"{windows_task.WHERE} gave no answer, so a task made earlier may still run too, at its old "
    "time: look in Task Scheduler in Windows."
)
TASK_OFF = "Windows has an embeddington task, but it is turned off there."
OLD_TASK = (
    "If you turned this on through Windows before, that task may still run: look in Task Scheduler "
    'in Windows for a name that starts with "embeddington update".'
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


class _Agent:
    """A Mac's own scheduler, for the code that a Mac and WSL2 share."""

    name = "launchd"
    words = "the launchd agent"
    can_save = (
        "See that `crontab -e` can save (on macOS the Terminal app may need Full Disk Access)"
    )

    @staticmethod
    def state(_run, _env, home):
        return "there" if launchd.present(home) else "absent"

    @staticmethod
    def time(_run, _env, home):
        return launchd.installed_time(home)

    @staticmethod
    def remove(run, _env, home):
        return launchd.remove(run, home=home)

    @staticmethod
    def install(run, repo_root, **kw):
        return launchd.install(run, repo_root, **kw)

    @staticmethod
    def refresh(run, repo_root, **kw):
        return launchd.refresh(run, repo_root, strict=True, **kw)

    @staticmethod
    def still_there(home):
        return (
            f"the new launchd agent couldn't be taken away: {launchd.agent_path(home)} is still "
            "there, so macOS may run the update too."
        )


class _Task:
    """Windows' Task Scheduler, for the code that a Mac and WSL2 share."""

    name = "task-scheduler"
    words = f"the task in {windows_task.WHERE}"
    can_save = "See that `crontab -e` can save"

    @staticmethod
    def state(run, env, _home):
        return task(run, env=env).state

    @staticmethod
    def time(run, env, _home):
        return task(run, env=env).time

    @staticmethod
    def remove(run, env, home):
        outcome = windows_task.remove(run, env=env, home=home)
        if outcome != "no-windows":
            return outcome
        # It answered a moment ago, or nobody would have come here.
        raise _windows_gone(
            run, env, f"so an embeddington task in {windows_task.WHERE} may still run."
        )

    @staticmethod
    def install(run, repo_root, **kw):
        return windows_task.install(run, repo_root, **kw)

    @staticmethod
    def refresh(run, repo_root, **kw):
        return windows_task.refresh(run, repo_root, strict=True, **kw)

    @staticmethod
    def still_there(_home):
        return (
            f"the new task in {windows_task.WHERE} couldn't be taken away, so Windows may run the "
            "update too."
        )


def delete_task(run, *, env=None):
    """How a person deletes our task in Windows, and not another distribution's. Never raises.

    Args:
        run: runner.run-compatible callable, to ask for the distribution's name.
        env: See the module docstring.

    Returns:
        One sentence, with the end of the task's name when that is known.
    """
    ending = windows_task.ending(run, env=env)
    if ending:
        which = f'the "embeddington update" task that ends in "{ending}".'
    else:
        which = (
            'the task whose name starts with "embeddington update" and ends in the name of this '
            "distribution and your Linux user."
        )
    return f"Open Task Scheduler in Windows and delete {which}"


def _windows_gone(run, env, so):
    """EMB-62 for Windows programs that could be started a moment ago; ``so`` says what follows."""
    return SetupError(
        "EMB-62",
        f"Windows programs can't be started from here any more, {so}",
        delete_task(run, env=env),
        evidence=Evidence("powershell.exe", None, ""),
    )


def _is_wsl2(platform):
    return platform == "wsl2"


def _own(run, platform, env):
    """The system's own scheduler, or None where there is only cron.

    A Windows that didn't answer in time is there, like one that refuses.
    """
    if _is_mac(platform):
        return _Agent
    if _is_wsl2(platform) and task(run, env=env).state != "no-windows":
        return _Task
    return None


def _as_shown(run, platform, env, windows):
    """`_own` for a change that a person approved, asked anew.

    Raises `NotAsShown` when ``windows`` (what the preview was about; None: no preview) isn't so
    now.
    """
    if windows is None or not _is_wsl2(platform):
        return _own(run, platform, env)
    windows_task.forget()
    own = _own(run, platform, env)
    if (own is not None) is not windows:
        now = "can be started from here again" if own else "can't be started from here any more"
        raise NotAsShown(
            f"Windows programs {now}, which isn't what you were shown, so nothing was changed."
        )
    return own


def task(run, *, env=None):
    """Our task in Windows, for what shows it. Never raises.

    Args:
        run: runner.run-compatible callable, to ask Windows.
        env: See the module docstring.

    Returns:
        A `windows_task.Look`; "unknown" also when Windows didn't answer in time.
    """
    try:
        return windows_task.look(run, env=env)
    except TimeoutExpired:
        return windows_task.Look("unknown", None)


def remove_task(run, *, env=None, home=None):
    """Delete our task in Windows, and leave a crontab line alone.

    Args:
        run: runner.run-compatible callable.
        env: See the module docstring.
        home: The user's home directory (default: Path.home()).

    Returns:
        "removed" or "absent".

    Raises:
        SetupError: EMB-62 when the task may still be there. Its fix is to delete the task in
            Windows: the uninstall asks for this, so no command of ours is left to try again.
    """
    try:
        return _Task.remove(run, env, home)
    except SetupError as err:
        raise SetupError(
            err.code, err.friendly, delete_task(run, env=env), evidence=err.evidence
        ) from err


def task_command(repo_root, *, which=None, env=None, home=None):
    """The shell command the task in Windows runs.

    Args:
        repo_root: the clone root the job cd's into.
        which: shutil.which-compatible; injected in tests.
        env: See the module docstring.
        home: The user's home directory (default: Path.home()).

    Returns:
        The command ``/bin/sh -c`` gets.
    """
    return windows_task.command(repo_root, which=which, env=env, home=home)


def scheduler(run, *, platform=None, home=None, env=None):
    """What runs the nightly update now. Raises only a time limit of ``run``.

    With both a system's own schedule and our line, the answer is the system's: it is what
    there should be. A task that somebody disabled in Windows runs nothing.

    Args:
        run: runner.run-compatible callable, to read the crontab and ask Windows.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).
        env: See the module docstring.

    Returns:
        "launchd", "task-scheduler", "cron", or None when nothing is known to be scheduled
        (see `unknown`).
    """
    own = _own(run, platform, env)
    if own and own.state(run, env, home) == "there":
        return own.name
    return "cron" if cron.cron_line_present(run) else None


def present(run, *, platform=None, home=None, env=None):
    """True when a nightly update is scheduled. Raises only a time limit of ``run``.

    Args:
        run: runner.run-compatible callable, to read the crontab and ask Windows.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).
        env: See the module docstring.

    Returns:
        True for a Mac's agent, a task in Windows or our crontab line. False also when that
        isn't known (see `unknown`).
    """
    return scheduler(run, platform=platform, home=home, env=env) is not None


def installed_time(run, *, platform=None, home=None, env=None):
    """The time of day the nightly update runs. Raises only a time limit of ``run``.

    An agent's or a task's time comes first. When it can't be read the answer is None, never
    the crontab's time.

    Args:
        run: runner.run-compatible callable, to read the crontab and ask Windows.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).
        env: See the module docstring.

    Returns:
        Zero-padded 24-hour ``"HH:MM"``, or None when it isn't known.
    """
    own = _own(run, platform, env)
    if own and own.state(run, env, home) == "there":
        return own.time(run, env, home)
    return cron.installed_time(run)


def on_old_cron(run, *, platform=None, home=None, env=None):
    """True while our crontab line is there on a system with a better scheduler.

    Args:
        run: runner.run-compatible callable, to read the crontab and ask Windows.
        platform: See the module docstring.
        home: Taken like the other readers; an agent or task beside the line changes nothing.
        env: See the module docstring.

    Returns:
        True only with our line, on a Mac or on a WSL2 that can ask Windows.
    """
    if not (_is_mac(platform) or _is_wsl2(platform)):
        return False
    return _own(run, platform, env) is not None and cron.cron_line_present(run)


def unknown(run, *, platform=None, home=None, env=None):
    """What couldn't be read, so that a schedule may be there though no reader says so.

    Args:
        run: runner.run-compatible callable, to read the crontab and ask Windows.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).
        env: See the module docstring.

    Returns:
        ``"your crontab"``, ``"Windows' Task Scheduler"``, both joined by "and", or "". Always
        "" where there is only cron: on Linux, and on a WSL2 that can't ask Windows
        (`windows_not_asked`).
    """
    own = _own(run, platform, env)
    if own is None:
        return ""
    silent = own is _Task and own.state(run, env, home) == "unknown"
    unread = [place("cron")] if crontab_unreadable(run) else []
    return " and ".join([*unread, windows_task.WHERE] if silent else unread)


def windows_not_asked(run, *, platform=None, home=None, env=None):
    """True on a WSL2 from which no Windows program can be started, so that cron is used.

    A task from an earlier time may still be there, and no other answer here says so. A caller
    that removes everything asks this first, and not only afterwards: once Windows has answered,
    a later failure is an error and never counts as this.

    Args:
        run: runner.run-compatible callable, to ask Windows.
        platform: See the module docstring.
        home: Taken like the other readers; a task isn't in the home folder.
        env: See the module docstring.

    Returns:
        False on a Mac and on Linux, where nothing is run, and for a Windows that is there but
        refuses or doesn't answer in time.
    """
    return _is_wsl2(platform) and task(run, env=env).state == "no-windows"


def can_move(run, *, env=None):
    """Whether a WSL2 can be offered the move from its crontab line to Windows.

    That takes a Windows that answers, and whose task nobody turned off there.

    Args:
        run: runner.run-compatible callable, to read the crontab and ask Windows.
        env: See the module docstring.

    Returns:
        False also without an embeddington line in the crontab.
    """
    return task(run, env=env).state in ("absent", "there") and cron.cron_line_present(run)


def missing(platform, run=None, *, env=None):
    """How to say that no nightly update is scheduled.

    Args:
        platform: See the module docstring.
        run: runner.run-compatible callable, to see whether a WSL2 can ask Windows. Without it
            that is taken for granted.
        env: See the module docstring.

    Returns:
        ``"this Mac has no nightly update"``, ``"this WSL2 has no nightly update"`` or ``"your
        crontab has no embeddington line"``.
    """
    if _is_mac(platform):
        return "this Mac has no nightly update"
    if _is_wsl2(platform) and not (run and windows_not_asked(run, platform=platform, env=env)):
        return "this WSL2 has no nightly update"
    return "your crontab has no embeddington line"


def place(name):
    """Where the schedule lives, in words that fit after "from" or "in".

    Args:
        name: "launchd", "task-scheduler" or "cron", as `scheduler` answers.

    Returns:
        ``"a launchd agent"``, ``"Windows' Task Scheduler"`` or ``"your crontab"``.
    """
    if name == "task-scheduler":
        return windows_task.WHERE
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


def check_takeover(run, *, platform="darwin"):
    """Whether our crontab line is there, after checking that it can be taken over.

    A Mac used only over SSH has a working cron job; an agent there would wait for a login
    that may never come.

    Args:
        run: runner.run-compatible callable.
        platform: "darwin" or "wsl2".

    Returns:
        True when the line is there.

    Raises:
        SetupError: EMB-62 when the crontab can't be read, or a Mac's has the line while nobody
            is logged in on the desktop.
    """
    line = _line_there(run)
    if _is_mac(platform):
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
    """Whether the crontab has our line, read so that an unreadable one stops the change."""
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
    windows=None,
):
    """Turn the nightly update on, without asking anything.

    A Mac gets the agent and WSL2 the task in Windows, and only then the crontab line goes, so
    that a failure on the way leaves something running.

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
        windows: What a person approved on WSL2: True for a task in Windows, False for a
            crontab line. When it can't be that any more, nothing is changed.

    Returns:
        "installed"; with cron also "installed-cron-down"; on a Mac where nobody is logged in
        on the desktop "installed-next-login".

    Raises:
        SetupError: EMB-62. The message says what is scheduled afterwards. `NotAsShown` when it
            can't be as ``windows`` says.
        ValueError: When ``time`` isn't a 24-hour time.
    """
    own = _as_shown(run, platform, env, windows)
    if own is None:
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
        if own is not _Agent:
            raise
        if not no_line:
            raise _may_vouch(err) from err
        line = False
    if own is _Agent:
        _need_login_for(run, line)
    # One that isn't known is taken for an older one: that is never taken away.
    had_one = own.state(run, env, home) not in ("absent", "off")
    try:
        outcome = own.install(run, repo_root, time=time, which=which, env=env, home=home)
    except SetupError as err:
        if line:
            raise _also(err, _LINE_THERE) from err
        raise
    if line:
        try:
            cron.remove_cron_lines(run)
        except SetupError as err:
            raise _line_stayed(own, run, time, had_one, env, home, err) from err
    return outcome


def _line_stayed(own, run, time, had_one, env, home, err):
    """The error for a crontab line that couldn't go; a new agent or task is taken away first."""
    if had_one:
        said = (
            f"Both are set up now: {own.words}, at {time}, and the embeddington line in "
            "your crontab, which couldn't be removed."
        )
        return SetupError("EMB-62", said, _REMOVE_LINE, evidence=err.evidence)
    try:
        own.remove(run, env, home)
    except SetupError as stuck:
        said = (
            "Your crontab couldn't be changed, so your crontab line is as it was, and "
            f"{own.still_there(home)}"
        )
        return SetupError(
            "EMB-62", said, stuck.fix, fix_command=stuck.fix_command, evidence=err.evidence
        )
    return SetupError(
        "EMB-62",
        "Your crontab couldn't be changed, so the nightly schedule wasn't changed and your "
        "crontab line is as it was.",
        f"{own.can_save}, then try again.",
        evidence=err.evidence,
    )


def remove(run, *, platform=None, home=None, env=None, windows=None):
    """Turn the nightly update off: a Mac's agent or the task in Windows first, then the line.

    A crontab line goes even when the agent or task can't be removed. `windows_not_asked` says
    when nobody looked for a task.

    Args:
        run: runner.run-compatible callable.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).
        env: See the module docstring.
        windows: As `install` takes it.

    Returns:
        "removed", or "absent" when there was nothing to remove.

    Raises:
        SetupError: EMB-62. The message says what is left. `NotAsShown` when it can't be as
            ``windows`` says.
    """
    return _remove(_as_shown(run, platform, env, windows), run, env, home)


def _remove(own, run, env, home):
    """`remove` with the scheduler that was checked: asked again, Windows can have gone."""
    if own is None:
        return cron.remove_cron_lines(run)
    try:
        gone = own.remove(run, env, home)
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
        if gone == "absent":
            raise
        raise SetupError(
            "EMB-62",
            f"T{own.words[1:]} is gone, but your crontab couldn't be checked and cleared, so "
            "an embeddington line in it would still run the update.",
            "Look with `crontab -e` and remove any embeddington line.",
            evidence=err.evidence,
        ) from err
    return "removed" if "removed" in (gone, line) else "absent"


def turn_off(run, *, platform=None, home=None, env=None, windows=None):
    """`remove` for a person's "off", which an unreadable crontab stops only where cron is all.

    Where an administrator doesn't allow `crontab`, no "off" could ever be carried out.

    Args:
        run: runner.run-compatible callable.
        platform: See the module docstring.
        home: The user's home directory (default: Path.home()).
        env: See the module docstring.
        windows: As `install` takes it.

    Returns:
        `remove`'s outcome, or "unread" for a crontab that can't be read: any agent or task is
        gone, and nobody knows about a line (`LINE_MAY_RUN`).

    Raises:
        SetupError: EMB-62, as `remove` does: an agent or task that can't be removed, or a
            crontab that can be read and not written. `NotAsShown` as `remove`.
    """
    own = _as_shown(run, platform, env, windows)
    if own is None or not crontab_unreadable(run):
        return _remove(own, run, env, home)
    try:
        own.remove(run, env, home)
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


def set_time(
    run,
    repo_root,
    time,
    *,
    which=None,
    platform=None,
    env=None,
    home=None,
    tell=lambda _sentence: None,
):
    """Give the schedule that is there a new time; with none, do nothing.

    Beside a Windows that gives no answer, a crontab line that is there gets it all the same.
    What was passed over is told from here: asked again, Windows can have come back.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the job cd's into.
        time: The new ``"HH:MM"``.
        which: shutil.which-compatible; injected in tests.
        platform: See the module docstring.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).
        tell: Called with a sentence for what may still run at its old time on WSL2, because
            it couldn't be reached: `TASK_OLD_TIME`, `OLD_TASK` or `LINE_MAY_RUN`.

    Returns:
        "refreshed", "unchanged", or "absent" when nothing is scheduled.

    Raises:
        SetupError: EMB-62. With both, the message says when only the agent or task has the
            new time.
    """
    kw = {"which": which, "env": env, "home": home}
    own = _own(run, platform, env)
    if own is None:
        outcome = _set_line_time(run, repo_root, time, **kw)
        if _is_wsl2(platform):
            tell(OLD_TASK)
        return outcome
    passed_over = None
    try:
        line = _line_there(run)
    except TimeoutExpired:
        raise  # it may be there, and would keep the old time beside the new one
    except SetupError as err:
        if own.state(run, env, home) != "there":
            if own is _Agent:
                raise _may_vouch(err) from err
            raise
        line = False  # as in `refresh`
        if own is _Task:
            passed_over = LINE_MAY_RUN
    try:
        renewed = own.refresh(run, repo_root, time=time, **kw)
        if renewed == "no-windows":  # it answered a moment ago
            raise _windows_gone(run, env, "so the update time wasn't changed.")
    except SetupError as err:
        if not line:
            raise
        if own is _Agent or own.state(run, env, home) != "unknown":
            raise _also(err, _LINE_THERE) from err
        renewed, passed_over = "absent", TASK_OLD_TIME  # as in `refresh`
    if not line:
        if passed_over:
            tell(passed_over)
        return renewed
    try:
        outcome = _set_line_time(run, repo_root, time, **kw)
    except SetupError as err:
        if renewed == "absent":
            raise
        raise SetupError(
            "EMB-62",
            f"T{own.words[1:]} runs at {time}, but your crontab couldn't be changed, so the "
            "embeddington line there keeps its old time.",
            _REMOVE_LINE,
            evidence=err.evidence,
        ) from err
    if passed_over:
        tell(passed_over)
    return "refreshed" if "refreshed" in (renewed, outcome) else outcome


def _line_kept(own):
    """The error for a crontab line beside ``own`` that couldn't be written anew."""
    return SetupError(
        "EMB-62",
        "Couldn't write the crontab, so your crontab line is as it was. It may still name an "
        "old folder or container runtime.",
        f"{own.can_save}, then try again.",
    )


def refresh(console, run, repo_root, *, which=None, platform=None, env=None, home=None):
    """Renew what is scheduled, so that it points at this clone and runtime. Never raises.

    A Mac's agent or the task in Windows, and a crontab line, are each renewed when they are
    there, and a failure is shown. A line never becomes an agent or a task here, and a task that
    somebody disabled stays as it is. Beside an agent or task a crontab that can't be read is no
    failure, or every update would fail on a Mac that doesn't allow `crontab`. A line can still be
    in it (one written by hand, or one that couldn't be removed), so `LINE_MAY_RUN` is shown when
    the agent or task changed. The same goes the other way round for a line beside a Windows that
    always refuses (`TASK_MAY_RUN`). Where there is only cron it is the crontab line alone,
    silently.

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
    own = _Agent if _is_mac(platform) else _Task if _is_wsl2(platform) else None
    renewed = line = "failed"
    own_error = line_error = None
    try:
        # Without a look first: this one has a time limit of its own, for a nightly run.
        renewed = own.refresh(run, repo_root, **kw) if own else "no-windows"
    except SetupError as err:
        own_error = err
    if renewed == "no-windows":
        return cron.refresh_cron_line(run, repo_root, **kw)
    try:
        line = cron.refresh_cron_line(run, repo_root, strict=True, **kw)
        if line == "failed":
            line_error = _line_kept(own)
    except SetupError as err:
        if renewed in ("refreshed", "unchanged") and crontab_unreadable(run):
            line = "absent"
            if renewed == "refreshed":
                console.print(LINE_MAY_RUN)
        else:
            line_error = err
    if own_error and own is _Task and line in ("refreshed", "unchanged"):
        if task(run, env=env).state == "unknown":
            own_error, renewed = None, "absent"
            if line == "refreshed":
                console.print(TASK_MAY_RUN)
    if own_error:
        if line in ("refreshed", "unchanged"):
            own_error = _also(own_error, _LINE_THERE)
        ui.show_error(console, own_error)
    if line_error:
        if renewed == "refreshed":
            line_error = _also(line_error, f"T{own.words[1:]} was renewed.")
        ui.show_error(console, line_error)
    for outcome in ("failed", "refreshed", "unchanged"):
        if outcome in (renewed, line):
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

    Where a Mac's agent, the task in Windows or, beside one of these schedulers, our crontab line
    is there, nobody is asked, attended or not: what is there is renewed (`refresh`). A line
    becomes an agent or a task only through a change the person approves. When Windows gives no
    answer it is `refresh` too, which shows why: a question would take a task that may be there
    for none.

    Args:
        console: rich Console.
        run: runner.run-compatible callable.
        repo_root: the clone root the job cd's into.
        assume_yes: unattended: no prompt, and nothing new is turned on.
        input_fn: prompt reader.
        platform: See the module docstring.
        default: What Enter answers (False for someone who turned the updates off). A task that
            is turned off in Windows is always left so by Enter; a yes keeps its time.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).
        person: True when a person answers in a terminal. Only they can say that there is no
            line in a Mac's crontab that can't be read; `UNREAD_RISK` comes with that question.

    Returns:
        `cron.install_cron`'s outcomes; on a Mac also "installed-next-login"; on a Mac and with
        Windows also `refresh`'s for a schedule that was there. There, with a crontab that can't
        be read, a yes fails and shows why, unless on a Mac a person then says that no line is in
        it; a no counts, and says that a line may still run.
    """
    own = _own(run, platform, env)
    if own is None:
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
    state = own.state(run, env, home)
    line = unread = False
    try:
        line = _line_there(run)
    except SetupError:
        unread = True
    if line or state in ("there", "unknown"):
        return refresh(console, run, repo_root, platform=platform, env=env, home=home)
    if assume_yes:
        return "skipped-unattended"
    time, question = cron.DEFAULT_TIME, cron.OFFER_QUESTION
    if state == "off":
        time = windows_task.time_when_off(run, env=env) or time
        question, default = f"Turn it on again, daily at {time}?", False
        console.print(TASK_OFF)
    try:
        if not ui.confirm(console, question, default=default, input_fn=input_fn):
            if unread:
                console.print(LINE_MAY_RUN)
            return "declined"
        no_line = False
        if unread and person and own is _Agent:
            console.print(UNREAD_RISK)
            no_line = ui.confirm(console, NO_LINE_QUESTION, default=False, input_fn=input_fn)
        return install(
            run,
            repo_root,
            time=time,
            platform=platform,
            env=env,
            home=home,
            no_line=no_line,
        )
    except SetupError as err:
        ui.show_error(console, err)
        return "failed"
