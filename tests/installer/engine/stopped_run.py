"""A real process that runs one flow and hangs in a step, for the tests that stop it.

Usage: ``stopped_run.py FLOW HOW``. FLOW is ``install`` or ``update``, or ``setup`` for an
update started with ``embeddington-setup``. HOW is ``hang`` (a step
says ``ready`` on stderr and sleeps 30 s), ``json`` (the same, with its steps written to the
progress file, as the app starts a run), ``nohup`` (the same with SIGHUP ignored, as nohup
starts a program, and a 1 s sleep), or ``swallow`` (like ``hang``, in a step that catches every
Exception). The step functions are the tests' stand-ins, so nothing real is touched.
"""

import os
import signal
import sys
import time
from datetime import datetime, timezone

from installer import cli, command, stopping
from installer.engine import progress
from tests.installer.test_cli import ALL_GOOD, FRESH, Recorder, make_deps


def main(flow, how):
    """Run ``flow`` through the ``embeddington`` command's own entry point."""
    # A shell starts its background jobs with Ctrl-C ignored, and this may be under one.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    if how == "nohup":
        signal.signal(signal.SIGHUP, signal.SIG_IGN)

    def step(*_args, **_kwargs):
        print("ready", file=sys.stderr, flush=True)
        try:
            # In slices: a signal that lands just before a sleep starts doesn't wake it.
            for _ in range(10 if how == "nohup" else 300):
                time.sleep(0.1)
        except Exception:  # noqa: BLE001 - what a careless step does
            if how != "swallow":
                raise

    deps = make_deps(Recorder(state=FRESH if flow == "install" else ALL_GOOD))
    deps["compose_up"] = step
    if flow == "setup":
        cli._production_deps, cli.runlog.open_log = lambda *_a, **_k: deps, lambda _dir: None
        return cli.setup(["--update", "--yes"])
    if how == "json" and flow == "install":  # the app's own way in reads this whole machine first
        on_step = progress.from_env(os.environ, now=lambda: datetime.now(timezone.utc))
        return stopping.run(lambda: cli.main(["--yes"], deps=deps, on_step=on_step))
    argv = ["install", "--yes"] if flow == "install" else ["update", "--yes"]
    argv += ["--json"] if how == "json" else []
    return command.main(argv, deps=deps, input_fn=lambda: "")


if __name__ == "__main__":
    raise SystemExit(main(*sys.argv[1:]))
