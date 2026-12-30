"""A run that goes on by itself: start an install or update, and tell how it is going.

A caller whose commands may not take long (Claude Code) starts the run as a process of its
own and comes back to ask about it. Everything is in ``<state_dir>/background``. ``run.lock``
there is both the lock and the run's description: the run holds the kernel lock for its whole
life, so "running" is never read from a process id and a killed run can't look alive.

Looking at that lock takes it for an instant, which a start would take for a run. So starting
and reading each hold a lock on the folder itself while they do it.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shlex
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from installer import runlog
from installer.engine import display, levels, progress
from installer.errors import SetupError

_REPO_ROOT = Path(__file__).resolve().parent.parent
# Terminal escapes: colours and cursor moves (CSI), and titles and links (OSC).
_ESCAPES = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?)")
_TAIL_BYTES = 65_536
_LINE_LIMIT = 200


def place_in(state_dir: Path) -> Path:
    """Return where the background run's folder is, without making it.

    Args:
        state_dir: The install's state directory.

    Returns:
        ``<state_dir>/background``.
    """
    return Path(state_dir) / "background"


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


def _description(place: Path) -> dict:
    """What ``run.lock`` says about the run, or nothing."""
    try:
        doc = json.loads((place / "run.lock").read_bytes())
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
            else ``prepare`` raises comes through as it is.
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
            f"Check that {state_dir} can be written and has free space, then run it again.",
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


def _spawn(ctx, place: Path, lock: int, flow: str, command: list[str]) -> None:
    """Describe the run in the locked file, give it new files, and start it."""
    os.fchmod(lock, 0o600)
    os.ftruncate(lock, 0)
    described = {"flow": flow, "started_at": ctx.now().isoformat(timespec="seconds")}
    os.write(lock, json.dumps(described).encode())
    steps = place / "progress.jsonl"
    env = {**ctx.env, progress.ENV_VAR: str(steps)}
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
    # Waited for on the side: a dropped Popen that still runs warns, and stays a zombie in a
    # caller that lives on. A caller that exits just drops the thread; the run goes on.
    with contextlib.suppress(RuntimeError):  # no thread to be had; the run is going all the same
        threading.Thread(target=run.wait, daemon=True).start()


def own_command(*args: str) -> str:
    """Return a command line that runs this install's ``embeddington``.

    It names the script beside the running Python, because a first install links
    ``embeddington`` onto the PATH only at its end.

    Args:
        *args: What to run it with, words that need no quoting.

    Returns:
        The script's full path, quoted for a shell where needed, then ``args``.
    """
    script = Path(sys.executable).with_name("embeddington")
    return " ".join((shlex.quote(str(script)), *args))


def _started(state_dir: Path, flow: str | None, *, already_running: bool) -> dict:
    return {
        "schema": 1,
        "kind": "run-started",
        "flow": flow,
        "already_running": already_running,
        "log": str(runlog.log_path(state_dir)),
        "check_with": own_command("status", "--json"),
    }


def read(state_dir: Path) -> dict | None:
    """Say how the last background run is going, or how it ended.

    Args:
        state_dir: The install's state directory.

    Returns:
        None when there never was a background run. Otherwise a dict with ``flow``,
        ``state`` (``running``, ``finished`` or ``stopped``), ``step``, ``number``, ``of``,
        ``started_at``, ``finished_at``, ``last_line``, ``log`` and ``result``. What can't
        be read is None. It never raises.
    """
    place = place_in(state_dir)
    run = dict.fromkeys(
        ("flow", "state", "step", "number", "of", "started_at", "finished_at", "last_line")
    )
    run["log"] = str(runlog.log_path(state_dir))
    run["result"] = None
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
    run["last_line"], run["result"] = _masked(tail, run["result"])
    return run


def _outcome(place: Path) -> dict:
    """``state``, and for a finished run ``finished_at`` and ``result``."""
    try:
        fd = os.open(place / "run.lock", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "running"}
        finally:
            os.close(fd)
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


def _last_line(path: Path) -> str | None:
    """The last line that isn't blank, without terminal escapes. Not yet safe to show."""
    try:
        with open(path, "rb") as f:
            cut = max(0, f.seek(0, os.SEEK_END) - _TAIL_BYTES)
            f.seek(cut)
            lines = f.read().decode("utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for index in range(len(lines) - 1, -1, -1):
        line = _ESCAPES.sub("", lines[index])
        if line.strip():
            # Without its start, a line can't be masked: what names the secret is gone.
            return None if cut and index == 0 else line
    return None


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
