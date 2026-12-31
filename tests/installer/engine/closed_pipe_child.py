"""A program for test_slow_adds: a releases command on fakes, in a process with real pipes.

One op of the command waits for a line on stdin, which the test sends once it has closed the
pipe this program speaks to. Then time passes until the phases' thread has spoken into it.
However the command ends, ``FOLDER/end.json`` says what is left in the fake stores.

Usage: ``python closed_pipe_child.py FOLDER add|migrate [--json]``.
"""

import dataclasses
import json
import socket
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402
from rich.console import Console  # noqa: E402

from installer import command, runner  # noqa: E402
from installer.engine.context import EngineContext  # noqa: E402
from tests.installer.engine.conftest import ctx_factory  # noqa: E402
from tests.installer.engine.test_release_changes import (  # noqa: E402
    sized_legacy,
    sized_stack,
    use,
)
from tests.installer.passing_time import PassingTime  # noqa: E402


def refuse(*_args, **_kwargs):
    """Nothing here may reach a real service."""
    raise ConnectionRefusedError("refused by the test")


def main(folder: Path, what: str, *flags: str) -> int:
    """Run the command; return its exit code."""
    patch = pytest.MonkeyPatch()
    patch.setattr(socket.socket, "connect", refuse)
    patch.setattr(socket.socket, "connect_ex", refuse)
    patch.setattr(runner, "http_post", refuse)
    make = ctx_factory.__wrapped__(folder, patch)
    time = PassingTime().patch(patch)
    if what == "add":
        stack, fakes = sized_stack(folder, "a"), None
        holder, op, args = stack.recorder, "ensure_lexical_index", ["add", "b"]
    else:
        stack, fakes = sized_legacy(folder)
        holder, op, args = fakes, "dump", ["migrate"]
    does = getattr(holder, op)

    def once_the_pipe_is_closed(*args, **kwargs):
        sys.stdin.readline()
        time.passes_until_the_thread_ends()
        return does(*args, **kwargs)

    setattr(holder, op, once_the_pipe_is_closed)
    use(patch, stack, fakes)

    def production(cls, repo_root, *, assume_yes=False, json_mode=False):
        console = Console(stderr=json_mode)
        ctx = make(interactive=True, input_fn=lambda *_: "y", console=console)
        return dataclasses.replace(ctx, assume_yes=assume_yes)

    patch.setattr(EngineContext, "production", classmethod(production))
    before = len(stack.qclient.points)
    try:
        return command.main(["releases", *args, *flags], input_fn=lambda *_: "y")
    finally:
        end = {
            "points_before": before,
            "points": len(stack.qclient.points),
            "ops": [call[0] for call in stack.recorder.calls],
        }
        (folder / "end.json").write_text(json.dumps(end), encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), *sys.argv[2:]))
