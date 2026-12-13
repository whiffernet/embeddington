"""Run an installer flow as a child process and stream what it does back to the app.

Long flows (install, update, check) run as ``embeddington <verb> ... --json`` in a child
process, never in the app's own process: the child can be stopped, and nothing it does can
draw on the terminal the app owns. The child gets no stdin (it can never wait on a prompt
nobody sees), its stderr is passed on a line at a time, its step events are read from its
own progress file (``EMBEDDINGTON_PROGRESS_FILE``, see `installer.engine.progress`) every
0.25 s, and its stdout, the one ``--json`` document, is parsed when it ends.

The child is started in its own process group, so `FlowRunner.stop` stops whatever it
started too (``docker compose`` and the like) and leaves no orphan behind. Children are
spawned with ``asyncio.create_subprocess_exec`` (ruling R4).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from consumer.state_paths import resolve_state_dir
from installer.engine.progress import ENV_VAR, ProgressFile

DEFAULT_COMMAND = (
    sys.executable,
    "-c",
    "from installer.command import main; raise SystemExit(main())",
)
# The installer's own CLI entry (``embeddington-setup``): the one that takes ``--desktop``.
CLI_COMMAND = (
    sys.executable,
    "-c",
    "from installer.cli import main; raise SystemExit(main())",
)
POLL_SECONDS = 0.25
# Seconds `FlowRunner.stop` waits after SIGTERM before it sends SIGKILL.
STOP_GRACE = 5.0
# Seconds to keep reading the child's pipes after it exits (a grandchild may hold them).
DRAIN_SECONDS = 2.0
# The longest stderr line passed on; a longer one is left out, with a note.
_LINE_LIMIT = 1 << 20


@dataclass(frozen=True)
class FlowResult:
    """How a child flow ended.

    Attributes:
        exit_code: The child's exit code (negative: the signal that ended it).
        doc: Its stdout parsed as JSON, or None when that wasn't one JSON document.
    """

    exit_code: int
    doc: dict | None


class FlowRunner:
    """Runs one child flow at a time and can stop it.

    Attributes:
        command: The argv the flow's own arguments are appended to.
        env: The child's environment (the progress file's path is added per run).
        state_dir: Where ``progress/<uuid>.jsonl`` files go.
    """

    def __init__(
        self,
        command: list[str] | None = None,
        env: Mapping[str, str] | None = None,
        state_dir: Path | None = None,
    ):
        """Set up the runner; nothing starts until `run`.

        Args:
            command: The argv prefix; defaults to this Python running
                ``installer.command.main``, the ``embeddington`` entry point.
            env: The child's environment; defaults to this process's.
            state_dir: The state folder; defaults to the one this environment resolves.
        """
        self.command = list(command) if command is not None else list(DEFAULT_COMMAND)
        self.env = dict(os.environ if env is None else env)
        self.state_dir = (
            Path(state_dir) if state_dir is not None else resolve_state_dir(self.env, Path.home())
        )
        self._proc: asyncio.subprocess.Process | None = None

    def desktop_runner(self) -> FlowRunner:
        """A second runner on the installer's own CLI, for ``--desktop --yes``.

        It shares this runner's environment and state folder; it runs its own child, so
        stopping it never touches this runner's.

        Returns:
            A new `FlowRunner` whose command is `CLI_COMMAND`.
        """
        return FlowRunner(list(CLI_COMMAND), self.env, self.state_dir)

    @property
    def running(self) -> bool:
        """Whether a child is running now."""
        return self._proc is not None and self._proc.returncode is None

    async def run(
        self,
        args: list[str],
        *,
        on_line: Callable[[str], None],
        on_step: Callable[[dict], None],
    ) -> FlowResult:
        """Run the flow to its end.

        Args:
            args: The flow's arguments, such as ``["install", "--answers", PATH, "--json"]``.
            on_line: Called with each stderr line (without its newline) as it arrives.
            on_step: Called with each new progress event (``step``, ``state``, ``detail``,
                ``at``), in order.

        Returns:
            The `FlowResult`, as soon as the child itself has exited (its pipes are read
            for at most `DRAIN_SECONDS` more).

        Raises:
            Exception: The first exception ``on_line`` raised, once the child is done; the
                remaining lines were still read and handed to it.
        """
        folder = self.state_dir / "progress"
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        progress = ProgressFile(folder / f"{uuid.uuid4().hex}.jsonl")
        env = {**self.env, ENV_VAR: str(progress.path)}
        seen = 0

        def poll() -> None:
            nonlocal seen
            events = progress.read()
            for event in events[seen:]:
                on_step(event)
            seen = max(seen, len(events))

        proc = await asyncio.create_subprocess_exec(
            *self.command,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=True,
            limit=_LINE_LIMIT,
        )
        self._proc = proc
        out = bytearray()
        line_errors: list[Exception] = []
        out_task = asyncio.ensure_future(_collect(proc.stdout, out))
        err_task = asyncio.ensure_future(_pump_lines(proc.stderr, on_line, line_errors))
        try:
            # ``returncode`` is set the moment the child exits. ``proc.wait()`` is not enough:
            # asyncio resolves it only once every pipe is closed too, and something the child
            # started can hold a pipe open for as long as it lives.
            while proc.returncode is None:
                await asyncio.sleep(POLL_SECONDS)
                poll()
            # Something the child started may hold its pipes open: wait a moment, not forever.
            await asyncio.wait({out_task, err_task}, timeout=DRAIN_SECONDS)
            poll()
        finally:
            for task in (out_task, err_task):
                task.cancel()
            if proc.returncode is None:  # cancelled mid-run: the child must not outlive us
                _signal_group(proc.pid, signal.SIGTERM)
                loop = asyncio.get_running_loop()
                loop.call_later(STOP_GRACE, _signal_group, proc.pid, signal.SIGKILL)
            else:
                _close_pipes(proc)
            with contextlib.suppress(OSError):
                progress.path.unlink()
        if line_errors:  # a bug in the caller's on_line: raised now the child is done
            raise line_errors[0]
        return FlowResult(proc.returncode, _parse(bytes(out)))

    async def stop(self) -> None:
        """Stop the running child and everything it started: SIGTERM, then SIGKILL.

        Waits up to `STOP_GRACE` seconds after SIGTERM. Does nothing when no child runs.
        """
        proc = self._proc
        if proc is None or proc.returncode is not None:
            return
        _signal_group(proc.pid, signal.SIGTERM)
        if not await _exited(proc, STOP_GRACE):
            _signal_group(proc.pid, signal.SIGKILL)
            await _exited(proc, STOP_GRACE)
        # Whatever the child started and left behind goes too.
        _signal_group(proc.pid, signal.SIGKILL)


async def _exited(proc: asyncio.subprocess.Process, timeout: float) -> bool:
    """Wait up to ``timeout`` s for the child itself to exit; True once it has.

    Polls ``returncode``, which is set when the child exits, rather than awaiting
    ``proc.wait()``, which also waits for pipes a process in another session may hold.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while proc.returncode is None:
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.05)
    return True


def _close_pipes(proc: asyncio.subprocess.Process) -> None:
    """Close our ends of an exited child's pipes, which a process it started may hold.

    The transport is asyncio's own; closing it after the child has exited closes the pipe
    transports only (it signals the child only while ``returncode`` is None).
    """
    transport = getattr(proc, "_transport", None)
    if transport is not None and proc.returncode is not None:
        transport.close()


def _signal_group(pid: int, sig: int) -> None:
    """Send ``sig`` to the process group the child leads; a group that's gone is fine."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


async def _pump_lines(
    stream: asyncio.StreamReader, on_line: Callable[[str], None], errors: list[Exception]
) -> None:
    """Pass each line of ``stream`` to ``on_line`` until it closes.

    A callback that raises doesn't stop the reading (a child writing to a full pipe would
    block): the error is kept in ``errors`` and the rest of the lines still go to it.
    """

    def hand_on(text: str) -> None:
        try:
            on_line(text)
        except Exception as exc:  # noqa: BLE001 - re-raised by FlowRunner.run at the end
            errors.append(exc)

    while True:
        try:
            raw = await stream.readline()
        except ValueError:  # over the limit: asyncio has already dropped the line
            hand_on("(a line too long to show was left out)")
            continue
        if not raw:
            return
        hand_on(raw.decode("utf-8", "replace").rstrip("\r\n"))


async def _collect(stream: asyncio.StreamReader, into: bytearray) -> None:
    """Append everything ``stream`` yields to ``into`` until it closes."""
    while chunk := await stream.read(65536):
        into.extend(chunk)


def _parse(out: bytes) -> dict | None:
    """Stdout as one JSON object, or None."""
    try:
        doc = json.loads(out.decode("utf-8", "replace"))
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None
