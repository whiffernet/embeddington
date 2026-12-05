"""The ``embeddington`` command: status, check, update, start and errors, from any directory.

``embeddington-setup`` stays the installer and menu. This is the everyday front door, and
it is deliberately thin: each subcommand maps onto a flag of `installer.cli.main` (or, for
``status``, onto `installer.status`). With no subcommand it opens the wizard on a terminal
and prints the status report anywhere else. ``update`` and ``start`` with no terminal on
stdin run unattended, exactly as with ``--yes``.

``--json`` output is exactly one JSON document on stdout, with no banner and no markup.
"""

import argparse
import json
import sys

from installer import cli, runner, status, ui


def _build_parser():
    parser = argparse.ArgumentParser(prog="embeddington")
    sub = parser.add_subparsers(dest="command")
    for name, text in (
        ("status", "show what is running, how fresh it is, and who can reach it"),
        ("check", "health check: change nothing, exit 0 when healthy"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("--json", action="store_true", help="print one JSON document")
    for name, text in (
        ("update", "get the latest code and data, then bring everything current"),
        ("start", "bring the local stack up (starts Docker if it can)"),
    ):
        p = sub.add_parser(name, help=text)
        p.add_argument("--yes", action="store_true", help="unattended: no prompts")
    p = sub.add_parser("errors", help="show the most recent errors, newest first")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    return parser


def _interactive():
    """True when both stdin and stdout are a terminal."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _stdin_is_terminal():
    """True when a person could answer a prompt: stdin is a terminal."""
    return sys.stdin is not None and sys.stdin.isatty()


def main(argv=None, *, console=None, deps=None, input_fn=input):
    """Entry point for the ``embeddington`` console script.

    Args:
        argv: arguments excluding the program name (default: sys.argv).
        console: a rich Console, or None for the production one.
        deps: the step-function bundle (see `installer.cli._production_deps`), or None for
            the real one. The injection seam tests use.
        input_fn: prompt reader.

    Returns:
        The process exit code.
    """
    args = _build_parser().parse_args(argv)
    console = ui.make_console() if console is None else console
    repo_root = cli._repo_root()

    def get_deps():
        return cli._production_deps(repo_root, None, runner.run) if deps is None else deps

    if args.command == "errors":
        from installer.engine import verbs
        from installer.engine.context import EngineContext

        ctx = EngineContext.production(repo_root, json_mode=args.json)
        return verbs.errors_verb(args, ctx)

    if args.command in (None, "status"):
        if args.command is None and _interactive():
            return cli.main([], console=console, deps=deps, input_fn=input_fn)
        report = status.collect_status(get_deps(), run=runner.run, repo_root=repo_root)
        if getattr(args, "json", False):
            print(json.dumps(report, indent=2))
        else:
            status.render_status(console, report)
        return 0

    forwarded = {"check": ["--check"], "update": ["--update"], "start": ["--start"]}[args.command]
    if getattr(args, "json", False):
        forwarded.append("--json")
    unattended = getattr(args, "yes", False)
    if args.command in ("update", "start") and not unattended and not _stdin_is_terminal():
        # Nobody can answer a prompt (Claude runs `embeddington start` this way), and a
        # prompt would end in EOFError. Unattended mode's guarantees apply instead: no
        # runtime install, no shell-profile edit, nothing touched in Claude Desktop.
        console.print(
            "[dim]No terminal to answer questions, so this runs unattended (as --yes).[/dim]"
        )
        unattended = True
    if unattended:
        forwarded.append("--yes")
    return cli.main(forwarded, console=console, deps=deps, input_fn=input_fn)


if __name__ == "__main__":
    raise SystemExit(main())
