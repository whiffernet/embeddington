"""The Mac's nightly update as a launchd agent, in one place.

A Mac gets an agent instead of a crontab line because launchd runs a missed job when the
Mac wakes. The agent counts as installed when its file is there and is ours: the output of
`launchctl` isn't an interface, so only its exit codes are read.
"""

import contextlib
import os
import plistlib
import shlex
import tempfile
import time as clock
from pathlib import Path

from installer import cron
from installer.errors import Evidence, SetupError
from installer.runlog import redact_urls

LABEL = "com.github.whiffernet.embeddington.update"
_SYSTEM_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
# `bootstrap` right after `bootout` answers 37 while the old job is still on its way out.
_IN_PROGRESS = 37
_RETRIES = 5
# How an error's sentence ends; `install` puts another ending there when it couldn't undo.
UNCHANGED = "so the launchd agent wasn't changed."
TURN_ON = "embeddington settings set updates.enabled on"
_TURN_OFF = "embeddington settings set updates.enabled off"
# `bootout` came first, so a failed reload of the old agent leaves nothing loaded.
_OFF = (
    "and the old schedule couldn't be loaded again: the launchd agent is off until the next "
    "login on the Mac's desktop, when macOS loads the old schedule again."
)


def agent_path(home):
    """Where the agent's file is.

    Args:
        home: The user's home directory (None: Path.home()).

    Returns:
        ``<home>/Library/LaunchAgents/<LABEL>.plist``.
    """
    home = Path.home() if home is None else Path(home)
    return home / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def agent(repo_root, *, which=None, time=cron.DEFAULT_TIME, env=None, home=None):
    """The agent that runs the nightly update, as `plistlib.dumps` takes it.

    It runs the crontab line's command. The PATH and the log are keys of their own, so a
    `cd` that macOS refuses still leaves a trace in the log.

    Args:
        repo_root: the clone root the job cd's into.
        which: shutil.which-compatible; injected in tests.
        time: The daily run time as ``"HH:MM"`` (24-hour).
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).

    Returns:
        The property list as a dict. It holds no password, key or token.

    Raises:
        ValueError: When ``time`` isn't a 24-hour time.
    """
    home = Path.home() if home is None else Path(home)
    # Both keys, always: launchd reads a missing one as "every".
    hour, minute = (int(part) for part in cron.normalize_time(time).split(":"))
    docker_dir = cron._docker_dir(which)
    log = str(home / "embeddington-update.log")
    command = cron.update_command(repo_root, quote=_quote, env=env, home=home)
    return {
        "Label": LABEL,
        "ProgramArguments": ["/bin/sh", "-c", command],
        "StartCalendarInterval": {"Hour": hour, "Minute": minute},
        "EnvironmentVariables": {
            "PATH": f"{docker_dir}:{_SYSTEM_PATH}" if docker_dir else _SYSTEM_PATH
        },
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def _quote(path):
    return shlex.quote(str(path))


def _read(home):
    """The agent's file as a dict, or None when it is missing, damaged or not ours."""
    try:
        job = plistlib.loads(agent_path(home).read_bytes())
        return job if job.get("Label") == LABEL else None
    except Exception:  # noqa: BLE001 - a damaged file raises many types; detection never raises
        return None


def present(home):
    """True when our agent's file is there. Never raises.

    Args:
        home: The user's home directory (None: Path.home()).

    Returns:
        True only for a readable property list with our label.
    """
    return _read(home) is not None


def installed_time(home):
    """The time of day the installed agent runs, as ``"HH:MM"``. Never raises.

    Args:
        home: The user's home directory (None: Path.home()).

    Returns:
        Zero-padded 24-hour ``"HH:MM"``, or None when there is no agent of ours or it
        doesn't run at exactly one time a day.
    """
    job = _read(home)
    when = job.get("StartCalendarInterval") if job else None
    if not isinstance(when, dict):
        return None
    try:
        return cron.normalize_time(f"{when['Hour']:d}:{when['Minute']:02d}")
    except (KeyError, TypeError, ValueError):
        return None


def _domain(uid):
    return f"gui/{os.getuid() if uid is None else uid}"


def desktop_login(run, *, uid=None):
    """True while the user is logged in on the Mac's desktop, where launchd can load a job.

    Args:
        run: runner.run-compatible callable.
        uid: The user's id (default: os.getuid()).

    Returns:
        Whether ``gui/<uid>`` exists. Only the exit code is read.
    """
    return run(["launchctl", "print", _domain(uid)]).rc == 0


def _write(path, data):
    """Put ``data`` at ``path`` in one step, mode 0644. Raises OSError."""
    path.parent.mkdir(parents=True, exist_ok=True)
    # Not named *.plist, so a leftover is never loaded at login.
    fd, temp = tempfile.mkstemp(prefix=".embeddington-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temp)


def _file_error(path, err):
    return SetupError(
        "EMB-62",
        f"Couldn't change {path} ({err.strerror}), {UNCHANGED}",
        "Check that the file and its folder are yours and can be written, then try again.",
    )


def _launchctl_error(command, res, again):
    """EMB-62 for a `launchctl` that failed; ``again`` is what the person can run again."""
    # Redact first, then cut, so a cut can't leave a credential the scrub no longer sees.
    said = redact_urls(res.err or res.out or "").strip()
    reason = " ".join(said.split())[-200:] or "no message"
    return SetupError(
        "EMB-62",
        f"`{command}` exited {res.rc} ({reason}), {UNCHANGED}",
        f"Run `{again}` from a Terminal window on the Mac's desktop. If it still fails, "
        "`launchctl`'s message above says why.",
        fix_command=again,
        evidence=Evidence(command, res.rc, said[-200:]),
    )


def _bootstrap(run, path, domain, sleep):
    """`launchctl bootstrap`, tried again while the old job is still on its way out."""
    res = run(["launchctl", "bootstrap", domain, str(path)])
    for _ in range(_RETRIES):
        if res.rc != _IN_PROGRESS:
            break
        sleep(1)
        res = run(["launchctl", "bootstrap", domain, str(path)])
    return res


def _load(run, path, uid, sleep, again):
    """Make launchd use the file at ``path``; return the outcome. Raises EMB-62."""
    domain = _domain(uid)
    target = f"{domain}/{LABEL}"
    # A label that was ever disabled can't be bootstrapped until it is enabled again.
    enabled = run(["launchctl", "enable", target])
    if enabled.rc == 127:
        raise _launchctl_error("launchctl enable", enabled, again)
    # Without a desktop login, launchd loads the file by itself at the next one.
    if not desktop_login(run, uid=uid):
        return "installed-next-login"
    run(["launchctl", "bootout", target])  # fails when the job isn't loaded: fine
    res = _bootstrap(run, path, domain, sleep)
    if res.rc != 0:
        raise _launchctl_error("launchctl bootstrap", res, again)
    return "installed"


def _take_back(run, path, before, ours, unloaded, domain, sleep):
    """Undo the new file after a failed load; return how the error's sentence ends."""
    try:
        if before is None:
            path.unlink()
        else:
            _write(path, before)
    except OSError:
        loads = f"and the new file {path} couldn't be taken back: "
        if unloaded:
            return loads + (
                "the launchd agent is off until the next login on the Mac's desktop, when "
                "macOS loads the new schedule."
            )
        return loads + "macOS loads the new schedule at the next login."
    if ours and unloaded and _bootstrap(run, path, domain, sleep).rc != 0:
        return _OFF
    return UNCHANGED


def install(
    run,
    repo_root,
    *,
    time,
    which=None,
    env=None,
    home=None,
    uid=None,
    sleep=clock.sleep,
    again=TURN_ON,
):
    """Write the agent and load it, without asking anything.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the job cd's into.
        time: The daily run time as ``"HH:MM"``.
        which: shutil.which-compatible; injected in tests.
        env: Environment mapping the state folder is resolved from (default: os.environ).
        home: The user's home directory (default: Path.home()).
        uid: The user's id (default: os.getuid()).
        sleep: time.sleep-compatible; injected in tests.
        again: The command an error tells the person to run again.

    Returns:
        "installed", or "installed-next-login" when nobody is logged in on the desktop:
        the file is in place and launchd loads it at the next login.

    Raises:
        SetupError: EMB-62 when the file can't be written or `launchctl` fails. The file
            that was there before is put back, and our old agent is loaded again. The
            message says when that didn't work.
        ValueError: When ``time`` isn't a 24-hour time.
    """
    data = plistlib.dumps(agent(repo_root, which=which, time=time, env=env, home=home))
    path = agent_path(home)
    ours = present(home)
    try:
        before = path.read_bytes() if path.exists() else None
        _write(path, data)
    except OSError as err:
        raise _file_error(path, err) from err
    try:
        return _load(run, path, uid, sleep, again)
    except SetupError as err:
        # Only `bootstrap` fails after `bootout` has unloaded the old job.
        unloaded = err.evidence.command == "launchctl bootstrap"
        ending = _take_back(run, path, before, ours, unloaded, _domain(uid), sleep)
        friendly = err.friendly.removesuffix(UNCHANGED) + ending
        raise SetupError(
            err.code, friendly, err.fix, fix_command=err.fix_command, evidence=err.evidence
        ) from err


def _stays_loaded(run, target, sleep):
    """Whether launchd still has the job after the looks a job that is ending needs."""
    for look in range(_RETRIES):
        if look:
            sleep(1)
        if run(["launchctl", "print", target]).rc != 0:
            return False
    return True


def remove(run, *, home=None, uid=None, sleep=clock.sleep):
    """Stop the agent and delete its file. A file that isn't ours is left alone.

    Args:
        run: runner.run-compatible callable.
        home: The user's home directory (default: Path.home()).
        uid: The user's id (default: os.getuid()).
        sleep: time.sleep-compatible; injected in tests.

    Returns:
        "removed", or "absent" when there is no agent of ours.

    Raises:
        SetupError: EMB-62 when there is no `launchctl`, the job stays loaded or the file
            can't be deleted.
    """
    if not present(home):
        return "absent"
    path = agent_path(home)
    target = f"{_domain(uid)}/{LABEL}"
    res = run(["launchctl", "bootout", target])
    if res.rc == 127:
        err = _launchctl_error("launchctl bootout", res, _TURN_OFF)
        said = f"{err.friendly} Its file is still at {path}."
        fix = f"Delete {path} yourself, then log out of the Mac and in again."
        raise SetupError(err.code, said, fix, evidence=err.evidence)
    # `bootout` also fails for a job that isn't loaded. One that is must keep its file, or
    # it would go on running with nothing left to show it.
    if res.rc != 0 and _stays_loaded(run, target, sleep):
        fix = f"launchctl bootout {target}"
        raise SetupError(
            "EMB-62",
            f"`launchctl bootout` exited {res.rc} and the launchd agent is still loaded, so "
            f"macOS still runs the nightly update. Its file is still at {path}.",
            f"Run `{fix}`, then delete {path}.",
            fix_command=fix,
            evidence=_launchctl_error("launchctl bootout", res, _TURN_OFF).evidence,
        )
    try:
        path.unlink(missing_ok=True)
    except OSError as err:
        raise SetupError(
            "EMB-62",
            f"The launchd agent is stopped, but {path} couldn't be deleted ({err.strerror}), "
            "so macOS loads it again at the next login.",
            f"Delete {path} yourself.",
        ) from err
    return "removed"


def refresh(
    run,
    repo_root,
    *,
    time=None,
    which=None,
    strict=False,
    env=None,
    home=None,
    uid=None,
    sleep=clock.sleep,
):
    """Silently rewrite an existing agent to the current form, and reload it.

    Under the agent's own run the file is only written: `bootout` would stop the update
    half way. launchd reads the new file at the next login.

    Args:
        run: runner.run-compatible callable.
        repo_root: the clone root the job cd's into.
        time: The new ``"HH:MM"``; None keeps the agent's time (or 06:00 when it has no
            single one).
        which: shutil.which-compatible; injected in tests.
        strict: When True, a failure raises its EMB-62 instead of returning "failed".
        env: Environment mapping the state folder and launchd's job name are read from
            (default: os.environ).
        home: The user's home directory (default: Path.home()).
        uid: The user's id (default: os.getuid()).
        sleep: time.sleep-compatible; injected in tests.

    Returns:
        "refreshed" | "unchanged" | "absent" | "failed".

    Raises:
        SetupError: EMB-62 with ``strict`` when the agent couldn't be changed.
        ValueError: When ``time`` isn't a 24-hour time.
    """
    env = os.environ if env is None else env
    if not present(home):
        return "absent"
    keep = time or installed_time(home) or cron.DEFAULT_TIME
    data = plistlib.dumps(agent(repo_root, which=which, time=keep, env=env, home=home))
    path = agent_path(home)
    try:
        try:
            if path.read_bytes() == data:
                return "unchanged"
            if env.get("XPC_SERVICE_NAME") == LABEL:
                _write(path, data)
                return "refreshed"
        except OSError as err:
            raise _file_error(path, err) from err
        install(
            run,
            repo_root,
            time=keep,
            which=which,
            env=env,
            home=home,
            uid=uid,
            sleep=sleep,
            # With a schedule there, turning it on again would change nothing.
            again=f"embeddington settings set updates.time {time}"
            if time
            else "embeddington update",
        )
    except SetupError:
        if strict:
            raise
        return "failed"
    return "refreshed"
