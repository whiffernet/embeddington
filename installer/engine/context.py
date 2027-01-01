"""EngineContext: every injected dependency of the engine in one frozen object.

Tests build one with fakes; production builds one with ``EngineContext.production``.
Heavy imports stay inside functions so plan mode runs with only ``rich`` installed.
"""

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from consumer.state_paths import resolve_state_dir
from installer.engine.levels import is_interactive


def this_platform():
    """Return "darwin", "wsl2" or "linux" for this machine."""
    if sys.platform == "darwin":
        return "darwin"
    try:
        if "microsoft" in Path("/proc/version").read_text().lower():
            return "wsl2"
    except OSError:
        pass
    return "linux"


@dataclass(frozen=True)
class EngineContext:
    """Everything the engine touches outside itself.

    Attributes:
        repo_root: The clone root.
        run: Subprocess callable (``installer.runner.run`` signature).
        http_get: Callable(url, timeout=) -> (status, body); an HTTP error is a status.
        env: Environment mapping.
        home: The user's home directory.
        platform: "darwin", "linux" or "wsl2".
        now: Callable returning the current UTC, timezone-aware datetime.
        sleep: Callable(seconds).
        console: A Rich console for human text (stderr under ``--json``).
        interactive: True when a person can answer prompts.
        assume_yes: True under ``--yes`` / ``EMBEDDINGTON_YES=1``.
        input_fn: Callable(prompt) -> str for prompts.
        which: Callable(name) -> path or None.
        exists: Callable(path) -> bool.
        go_on: Callable without arguments that a reading calls between two questions to a
            store. It raises `installer.runner.Left` once nobody wants the answer any more.
    """

    repo_root: Path
    run: Callable[..., Any]
    http_get: Callable[..., Any]
    env: Mapping[str, str]
    home: Path
    platform: str
    now: Callable[[], datetime]
    sleep: Callable[[float], None]
    console: Any
    interactive: bool
    assume_yes: bool
    input_fn: Callable[..., str]
    which: Callable[[str], str | None]
    exists: Callable[[Path], bool]
    go_on: Callable[[], None] = lambda: None

    @classmethod
    def production(cls, repo_root, *, assume_yes=False, json_mode=False):
        """Build the real context.

        Args:
            repo_root: The clone root.
            assume_yes: True under ``--yes``.
            json_mode: True when stdout must carry only a JSON document; the console
                then writes to stderr, otherwise to stdout.

        Returns:
            An EngineContext wired to the real machine.
        """
        import time

        from rich.console import Console

        from installer import runner

        env = os.environ
        return cls(
            repo_root=Path(repo_root),
            run=runner.run,
            http_get=runner.http_get,
            env=env,
            home=Path.home(),
            platform=this_platform(),
            now=lambda: datetime.now(timezone.utc),
            sleep=time.sleep,
            console=Console(stderr=json_mode),
            interactive=is_interactive(),
            assume_yes=assume_yes or env.get("EMBEDDINGTON_YES") == "1",
            input_fn=input,
            which=shutil.which,
            exists=lambda path: Path(path).exists(),
        )

    @property
    def schedule_where(self):
        """Where the nightly schedule is: the keywords `installer.schedule`'s functions take."""
        return {"platform": self.platform, "home": self.home, "env": self.env}

    def state_dir(self):
        """Return this user's state directory (not created here)."""
        return resolve_state_dir(self.env, self.home)
