"""A program for test_slow_adds: ``embeddington releases add b --json`` on fakes, in a process.

Its last phase waits for a line on stdin, which the test sends once it has closed this
program's stderr. Then time passes until the phases' thread has spoken into the closed pipe.

Usage: ``python closed_pipe_child.py FOLDER``, from the repository's root.
"""

import dataclasses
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
from tests.installer.engine.test_release_changes import sized_stack, use  # noqa: E402
from tests.installer.passing_time import PassingTime  # noqa: E402


def refuse(*_args, **_kwargs):
    """Nothing here may reach a real service."""
    raise ConnectionRefusedError("refused by the test")


def main(folder: Path) -> int:
    """Run the add; return its exit code."""
    patch = pytest.MonkeyPatch()
    patch.setattr(socket.socket, "connect", refuse)
    patch.setattr(socket.socket, "connect_ex", refuse)
    patch.setattr(runner, "http_post", refuse)
    make = ctx_factory.__wrapped__(folder, patch)
    time = PassingTime().patch(patch)
    stack = sized_stack(folder, "a")
    fill = stack.recorder.ensure_lexical_index

    def fill_after_the_pipe_closed():
        sys.stdin.readline()
        time.passes_until_the_thread_ends()
        return fill()

    stack.recorder.ensure_lexical_index = fill_after_the_pipe_closed
    use(patch, stack)

    def production(cls, repo_root, *, assume_yes=False, json_mode=False):
        console = Console(stderr=json_mode)
        ctx = make(interactive=True, input_fn=lambda *_: "y", console=console)
        return dataclasses.replace(ctx, assume_yes=assume_yes)

    patch.setattr(EngineContext, "production", classmethod(production))
    return command.main(["releases", "add", "b", "--json"], input_fn=lambda *_: "y")


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
