"""A run that goes on by itself: start an install or update, and tell how it is going.

A caller whose commands may not take long (Claude Code) starts the run as a process of its
own and comes back to ask about it. Everything is in ``<state_dir>/background``. ``run.lock``
there is both the lock and the run's description: the run holds the kernel lock for its whole
life, so "running" is never read from a process id and a killed run can't look alive.

`stop` ends a run the way Ctrl-C does. It needs the process id, which the start notes in
``run.lock``, and believes it only while the lock is held.

Looking at that lock takes it for an instant, which a start would take for a run. So starting
and reading each hold a lock on the folder itself while they do it.

A run in a terminal, or one that the app or the nightly schedule starts, has no such
description: whoever started it follows it. It holds ``terminal.lock`` for its whole life
(`in_front`), so that nothing else changes the install beside it.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from installer import path_shim, runlog
from installer.engine import display, levels, progress
from installer.errors import SetupError

_REPO_ROOT = Path(__file__).resolve().parent.parent
# Terminal escapes: colours and cursor moves (CSI), and titles and links (OSC).
_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?)")
TAIL_BYTES = 65_536
_LINE_LIMIT = 200
# Seconds between two looks at whether a run that was asked to stop has ended.
_LOOK_EVERY = 0.1
_IN_FRONT = "terminal.lock"
# The folders whose ``terminal.lock`` this process holds.
_ours: set[Path] = set()


def place_in(state_dir: Path) -> Path:
    """Return where the background run's folder is, without making it.

    Args:
        state_dir: The install's state directory.

    Returns:
        ``<state_dir>/background``.
    """
    return Path(state_dir) / "background"


def answers_kept(state_dir: Path) -> Path:
    """Return where an install in the background keeps the answers it was started with.

    Args:
        state_dir: The install's state directory.

    Returns:
        ``<state_dir>/background/answers.json``.
    """
    return place_in(state_dir) / "answers.json"


def folder(state_dir: Path) -> Path:
    """Return the background run's folder, made private.

    Args:
        state_dir: The install's state directory.

    Returns:
        ``<state_dir>/background``, created if missing, mode 0700.

    Raises:
        OSError: When it can't be created or made private.
    """
    path = place_in(state_dir)
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    return path


@contextlib.contextmanager
def _gate(place: Path, how: int) -> Iterator[None]:
    """Hold the folder's own lock, so a start and a reader never overlap."""
    fd = os.open(place, os.O_RDONLY)
    try:
        fcntl.flock(fd, how)
        yield
    finally:
        os.close(fd)


def fresh(path: Path) -> int:
    """Open a new, owner-only file at ``path`` to write.

    Never the last run's file emptied: what that run left behind may still be writing to it.

    Args:
        path: The file; one that is there is removed first.

    Returns:
        The open file descriptor.

    Raises:
        OSError: When it can't be made.
    """
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.fchmod(fd, 0o600)
    return fd


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _description(place: Path, lock: str = "run.lock") -> dict:
    """What the lock file says about the run, or nothing."""
    try:
        doc = json.loads((place / lock).read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    return doc if isinstance(doc, dict) else {}


def start(
    ctx, flow: str, command: list[str], *, prepare: Callable[[Path], None] | None = None
) -> dict:
    """Start ``command`` as a process of its own, unless a run is already going.

    The run gets its own session, no input, its output in the background folder, and the
    caller's environment plus the progress file's path. It inherits the held lock, so there
    is no moment in which nobody holds it.

    Args:
        ctx: The EngineContext.
        flow: ``install`` or ``update``.
        command: The program and its arguments.
        prepare: Called with the background folder, the lock held, before the run starts;
            not called when a run is already going. When it raises, nothing is started.

    Returns:
        The ``run-started`` document. When a run was already going, ``already_running`` is
        true, ``flow`` is that run's, and nothing is started or changed.

    Raises:
        SetupError: The folder can't be written or the program can't be started. Anything
            else ``prepare`` raises comes through as it is. EMB-94 beside a run that isn't in
            the background: nobody could follow that one from here.
    """
    state_dir = ctx.state_dir()
    try:
        place = folder(state_dir)
        with _gate(place, fcntl.LOCK_EX):
            lock = os.open(place / "run.lock", os.O_RDWR | os.O_CREAT, 0o600)
            try:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    going = _text(_description(place).get("flow"))
                    return _started(state_dir, going, already_running=True)
                _refuse_beside_one_in_front(place, "Nothing was started.")
                if prepare is not None:
                    prepare(place)
                _spawn(ctx, place, lock, flow, command)
            finally:
                # Closing, never unlocking: the lock is the run's as much as ours.
                os.close(lock)
    except OSError as exc:
        raise SetupError(
            "EMB-99",
            f"Couldn't start the run in the background: {exc}",
            f"Check that {state_dir} can be written, has free space and is on a local disk, "
            "then run it again.",
            rerun=True,
        ) from exc
    return _started(state_dir, flow, already_running=False)


def going(state_dir: Path) -> dict | None:
    """Say that a run is going, for a start to answer with before it does any work.

    A run can still start right after this says none is: `start` checks again.

    Args:
        state_dir: The install's state directory. Nothing is created in it.

    Returns:
        The ``run-started`` document with ``already_running`` true and that run's flow, or
        None when no run is going or that can't be told.
    """
    place = place_in(state_dir)
    with contextlib.suppress(OSError), _gate(place, fcntl.LOCK_SH):
        if _outcome(place).get("state") == "running":
            flow = _text(_description(place).get("flow"))
            return _started(state_dir, flow, already_running=True)
    return None


def going_in_front(state_dir: Path) -> str | None:
    """Say that another process runs an install or update that isn't in the background.

    Args:
        state_dir: The install's state directory. Nothing is created in it.

    Returns:
        One sentence that names the run, or None when none is going or that can't be told.
    """
    place = place_in(state_dir)
    try:
        with contextlib.suppress(OSError), _gate(place, fcntl.LOCK_SH):
            _refuse_beside_one_in_front(place, "")
    except SetupError as err:
        return err.friendly.strip()
    return None


@contextlib.contextmanager
def in_front(state_dir: Path, env: Mapping[str, str], flow: str) -> Iterator[None]:
    """Hold the install for a run that isn't in the background, for as long as it lasts.

    A run inside a run, and the background run itself, hold it already. Where nothing can be
    locked, the run goes on without: what it can't write it says itself.

    Args:
        state_dir: The install's state directory; its ``background`` folder is made if missing.
        env: The run's environment, as in `refuse_beside`.
        flow: ``install`` or ``update``.

    Yields:
        Nothing.

    Raises:
        SetupError: EMB-94 beside another run, before anything is done.
    """
    lock, key = None, place_in(state_dir).resolve()
    if key not in _ours and not _is_the_run(key, state_dir, env):
        with contextlib.suppress(OSError):
            place = folder(state_dir)
            with _gate(place, fcntl.LOCK_EX):
                _refuse_beside_any(place, "Nothing was changed.")
                lock = os.open(place / _IN_FRONT, os.O_RDWR | os.O_CREAT, 0o600)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    os.ftruncate(lock, 0)
                    os.write(lock, json.dumps({"flow": flow}).encode())
                    _ours.add(key)
                except OSError:
                    os.close(lock)
                    lock = None
    try:
        yield
    finally:
        if lock is not None:
            _ours.discard(key)
            os.close(lock)


def is_the_run(state_dir: Path, env: Mapping[str, str]) -> bool:
    """Whether this process is the background run, whose output goes to a file.

    Args:
        state_dir: The install's state directory.
        env: The process's environment.

    Returns:
        Whether it is. A run that the app shows while it goes on isn't.
    """
    return _is_the_run(place_in(state_dir).resolve(), state_dir, env)


def _is_the_run(place: Path, state_dir: Path, env: Mapping[str, str]) -> bool:
    """Whether this process is the background run: that carries its progress file."""
    steps = env.get(progress.ENV_VAR)
    return steps in {str(at / "progress.jsonl") for at in (place, place_in(state_dir))}


def _refuse_beside_one_in_front(place: Path, untouched: str) -> None:
    """Raise EMB-94 while another process holds ``terminal.lock``. Call it inside `_gate`."""
    if place.resolve() in _ours:
        return
    try:
        if not _held(place, _IN_FRONT):
            return
    except FileNotFoundError:
        return
    flow = _text(_description(place, _IN_FRONT).get("flow"))
    called = {"install": "An install", "update": "An update"}.get(flow, "A run")
    raise SetupError(
        "EMB-94",
        f"{called} is already running on this computer. {untouched}",
        "Wait until it has ended, then run this again. If it runs in another terminal, you can "
        "stop it there with Ctrl-C.",
    )


def refuse_beside(state_dir: Path, env: Mapping[str, str], *, untouched: str) -> None:
    """Refuse a change while another process installs or updates, in the background or not.

    Args:
        state_dir: The install's state directory. Nothing is created in it.
        env: The caller's environment. The run itself carries its progress file there: it isn't
            in its own way.
        untouched: The sentence that says what didn't happen, like "Nothing was changed."

    Raises:
        SetupError: EMB-94, naming the run and how to stop it.
        OSError: When it can't be told whether one is going.
    """
    place = place_in(state_dir)
    if _is_the_run(place, state_dir, env):
        return
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):  # there never was a run
        with _gate(place, fcntl.LOCK_SH):
            _refuse_beside_any(place, untouched)


def _refuse_beside_any(place: Path, untouched: str) -> None:
    """Raise EMB-94 beside a run of either kind. Call it inside `_gate`."""
    _refuse_beside_one_in_front(place, untouched)
    try:
        if not _held(place):
            return
    except FileNotFoundError:
        return
    flow = _text(_description(place).get("flow"))
    called = {"install": "An install", "update": "An update"}.get(flow, "A run")
    raise SetupError(
        "EMB-94",
        f"{called} is running in the background. {untouched}",
        f"Wait until it has ended, or stop it: {path_shim.own_command('stop', '--background')}. "
        f"To see how it is going, run: {path_shim.own_command('status')}. Then run this again.",
    )


def stop(state_dir: Path, *, wait: float = 60) -> dict | None:
    """End the run that is going, as Ctrl-C would, and wait until it has ended.

    A run is asked once. Asking again would only reach what it runs to clean up behind itself,
    so a second stop just waits.

    Args:
        state_dir: The install's state directory. Nothing is created in it.
        wait: Seconds to wait for its end.

    Returns:
        None when no run was going. Otherwise what `read` says about that run: ``stopped``, or
        ``finished`` when it got to its end by itself first. When another run has started since,
        only its ``flow`` is known and ``state`` is None.

    Raises:
        SetupError: EMB-99. It is still ending; or which process it is isn't known, and it goes
            on; or that can't be told.
    """
    place = place_in(state_dir)
    try:
        asked = _ask_to_stop(place)
        if asked is None:
            return None
        deadline = time.monotonic() + wait
        while _is_going(place, asked):
            if time.monotonic() >= deadline:
                raise _still_ending(asked)
            time.sleep(_LOOK_EVERY)
    except (FileNotFoundError, NotADirectoryError):
        return None  # no folder: there never was a run
    except OSError as exc:
        raise SetupError(
            "EMB-99",
            f"Couldn't stop the run in the background: {exc}",
            f"Check that {place} can be read and written, then try again.",
        ) from exc
    run = read(state_dir)
    if run and run["state"] != "running" and run["started_at"] == asked.get("started_at"):
        return run
    return {
        **dict.fromkeys(run or ("state",)),
        "flow": _text(asked.get("flow")),
        "log": str(runlog.log_path(state_dir)),
    }


def _ask_to_stop(place: Path) -> dict | None:
    """Send the run SIGTERM unless it had it already; its description, or None without a run."""
    with _gate(place, fcntl.LOCK_EX):  # no other run can start, nor another stop ask
        if not _held(place):
            return None
        described = _description(place)
        if described.get("stopping") is True:
            return described
        pid = described.get("pid")
        if not _leads_a_session(pid):
            raise SetupError(
                "EMB-99",
                f"Can't stop {_called(described)}: it can't be told which process it is. One "
                "possible reason: an older version started it. It goes on.",
                f"Let it finish. To see how it is going, run: {path_shim.own_command('status')}",
            )
        # The whole group, as Ctrl-C and the app's Stop do: git and the container runtime's
        # commands clean up behind themselves.
        with contextlib.suppress(ProcessLookupError):  # it has just ended
            os.killpg(pid, signal.SIGTERM)
        described["stopping"] = True
        with contextlib.suppress(OSError), open(place / "run.lock", "r+b") as f:
            f.write(json.dumps(described).encode())  # longer than what was there
        return described


def _leads_a_session(pid: object) -> bool:
    """Whether ``pid`` can be a run's: `_spawn` gives each a session of its own."""
    if type(pid) is not int or pid <= 1:
        return False
    try:
        return os.getsid(pid) == pid != os.getsid(0)
    except (OSError, OverflowError):
        return False


def _is_going(place: Path, asked: dict) -> bool:
    """Whether the run that was asked to stop still holds the lock (not when that is gone)."""
    with contextlib.suppress(FileNotFoundError), _gate(place, fcntl.LOCK_SH):
        if not _held(place):
            return False
        now = _description(place)
        return all(now.get(key) == asked.get(key) for key in ("pid", "started_at"))
    return False


def _called(described: dict) -> str:
    flow = _text(described.get("flow"))
    return f"the {flow} in the background" if flow else "the run in the background"


def _still_ending(described: dict) -> SetupError:
    called = _called(described)
    return SetupError(
        "EMB-99",
        f"{called[0].upper()}{called[1:]} was asked to stop, and is still ending. It finishes "
        "what it can't leave half done.",
        "Give it a few minutes. To see whether it has ended, run: "
        f"{path_shim.own_command('status')}",
    )


def _spawn(ctx, place: Path, lock: int, flow: str, command: list[str]) -> None:
    """Describe the run in the locked file, give it new files, and start it."""
    os.fchmod(lock, 0o600)
    os.ftruncate(lock, 0)
    described = {"flow": flow, "started_at": ctx.now().isoformat(timespec="seconds")}
    os.write(lock, json.dumps(described).encode())
    steps = place / "progress.jsonl"
    # Rich goes by COLUMNS, and would print 80 wide without a terminal.
    env = {**ctx.env, progress.ENV_VAR: str(steps), "COLUMNS": str(display.UNBROKEN)}
    if levels.actor(ctx.env, interactive=ctx.interactive) == "you":
        env[levels.ACTOR_VAR] = levels.ACTOR_APP  # the run has no terminal to tell it by
    os.close(fresh(steps))
    with (
        os.fdopen(fresh(place / "result.json"), "wb") as result,
        os.fdopen(fresh(place / "output.log"), "wb") as output,
    ):
        try:
            run = subprocess.Popen(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=result,
                stderr=output,
                pass_fds=(lock,),
                start_new_session=True,
            )
        except OSError as exc:
            raise SetupError(
                "EMB-99",
                f"Couldn't start the program for the background run: {exc}",
                f"Check that {command[0]} exists and can be run, then run it again.",
                rerun=True,
            ) from exc
    described["pid"] = run.pid
    with contextlib.suppress(OSError):  # it is going all the same, only `stop` can't end it
        os.pwrite(lock, json.dumps(described).encode(), 0)
    # Waited for on the side: a dropped Popen that still runs warns, and stays a zombie in a
    # caller that lives on. A caller that exits just drops the thread; the run goes on.
    with contextlib.suppress(RuntimeError):  # no thread to be had; the run is going all the same
        threading.Thread(target=run.wait, daemon=True).start()


def _started(state_dir: Path, flow: str | None, *, already_running: bool) -> dict:
    return {
        "schema": 1,
        "kind": "run-started",
        "flow": flow,
        "already_running": already_running,
        "log": str(runlog.log_path(state_dir)),
        "check_with": path_shim.own_command("status", "--json"),
    }


def read(state_dir: Path) -> dict | None:
    """Say how the last background run is going, or how it ended.

    Args:
        state_dir: The install's state directory.

    Returns:
        None when there never was a background run. Otherwise a dict with ``flow``,
        ``state`` (``running``, ``finished`` or ``stopped``), ``step``, ``number``, ``of``,
        ``started_at``, ``finished_at``, ``last_line``, ``log``, ``result`` and
        ``go_on_with`` (for a stopped run, the command that goes on with it). What can't be
        read is None. It never raises.
    """
    place = place_in(state_dir)
    run = dict.fromkeys(
        ("flow", "state", "step", "number", "of", "started_at", "finished_at", "last_line")
    )
    run["log"] = str(runlog.log_path(state_dir))
    run["result"] = run["go_on_with"] = None
    try:
        (place / "run.lock").stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        return run
    tail = None
    with contextlib.suppress(OSError), _gate(place, fcntl.LOCK_SH):
        # Looked at under the folder's lock: a start empties the file before it writes it.
        if not (place / "run.lock").stat().st_size:
            return None  # never described: no run got as far as starting
        described = _description(place)
        run["flow"] = _text(described.get("flow"))
        run["started_at"] = _text(described.get("started_at"))
        # The state first: once a run is over, what is read after it no longer changes.
        run.update(_outcome(place))
        run.update(_step(place))
        tail = _last_line(place / "output.log")
        if run["state"] == "stopped":
            run["go_on_with"] = _go_on_with(place, run["flow"])
    run["last_line"], run["result"] = _masked(tail, run["result"])
    return run


def _go_on_with(place: Path, flow: str | None) -> str:
    """The command that starts a stopped run again: with its own answers, for an install."""
    if flow == "update":
        return path_shim.own_command("update", "--background")
    answers = answers_kept(place.parent)
    if answers.is_file():
        return path_shim.own_command("install", "--answers", str(answers), "--background")
    return path_shim.own_command("install")


def _held(place: Path, lock: str = "run.lock") -> bool:
    """Whether a run holds the lock.

    Raises:
        OSError: When that can't be told: the lock file is there and can't be opened, or it
            isn't there.
    """
    fd = os.open(place / lock, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def _outcome(place: Path) -> dict:
    """``state``, and for a finished run ``finished_at`` and ``result``."""
    try:
        if _held(place):
            return {"state": "running"}
    except OSError:
        return {}
    try:
        with open(place / "result.json", "rb") as f:
            result = json.loads(f.read())
            written = os.fstat(f.fileno()).st_mtime
    except (OSError, ValueError, RecursionError):
        result = None
    if not isinstance(result, dict):
        return {"state": "stopped"}
    finished = datetime.fromtimestamp(written, timezone.utc).isoformat(timespec="seconds")
    return {"state": "finished", "finished_at": finished, "result": result}


def _step(place: Path) -> dict:
    """The last step that started, and its number among the steps of the flow that runs.

    The first event says which list that is: an install that finds an existing one runs the
    update's steps.
    """
    try:
        events = progress.ProgressFile(place / "progress.jsonl").read()
    except RecursionError:  # a line nested too deeply to parse
        return {}
    started = [e["step"] for e in events if e["state"] == "start" and isinstance(e["step"], str)]
    if not started:
        return {}
    steps = next(
        (s for s in (progress.INSTALL_STEPS, progress.UPDATE_STEPS) if started[0] == s[0]), ()
    )
    step = started[-1]
    number = steps.index(step) + 1 if step in steps else None
    return {"step": step, "number": number, "of": len(steps) or None}


def tail_lines(path: Path) -> list[str]:
    """Return the lines at the end of a run's output, without terminal escapes.

    At most `TAIL_BYTES` are read. A line that this limit cuts into is left out: without
    its start a line can't be masked, as what names the secret is gone. The lines are not
    yet safe to show: mask them first.

    Args:
        path: The output file.

    Returns:
        The lines, the oldest first.

    Raises:
        OSError: When the file can't be read.
    """
    with open(path, "rb") as f:
        cut = max(0, f.seek(0, os.SEEK_END) - TAIL_BYTES)
        f.seek(cut)
        lines = f.read().decode("utf-8", errors="replace").splitlines()
    return [_ESCAPES.sub("", line) for line in lines[1 if cut else 0 :]]


def _last_line(path: Path) -> str | None:
    """The last line with words, without terminal escapes. Not yet safe to show.

    An error card ends in its border, and its words are between two bars.
    """
    try:
        lines = tail_lines(path)
    except OSError:
        return None
    words = (line.strip(" │") if line.startswith("│") else line for line in reversed(lines))
    return next((line for line in words if line.strip(" ╰─╯")), None)


def _masked(line: str | None, result: dict | None) -> tuple[str | None, dict | None]:
    """Mask both as the debug bundle does; what can't be masked isn't shown."""
    if line is None and result is None:
        return None, None
    try:
        from installer.engine import bundle

        secrets = bundle.secret_values(SimpleNamespace(repo_root=_REPO_ROOT, env=os.environ))
        if line is not None:
            line = bundle.mask(line, secrets)
            # Dropping control characters can put a secret back together: mask once more.
            line = display.one_line(line, limit=len(line))
            line = display.one_line(bundle.mask(line, secrets), limit=_LINE_LIMIT)
        if result is not None:
            result = bundle._mask_data(result, secrets)
    except Exception:  # noqa: BLE001 - reading never raises, and never shows what it can't mask
        return None, None
    return line, result
