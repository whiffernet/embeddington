"""The ``embeddington`` command: the everyday verbs, from any directory.

``embeddington-setup`` stays the installer and menu. This is the everyday front door, and
it is deliberately thin: ``check``, ``update``, ``start`` and ``uninstall`` map onto flags of
`installer.cli.main`, ``status`` onto `installer.status`, and the engine verbs
(``stop``, ``errors``, ``news``, ``propose``, ``pending``, ``approve``, ``reject``, ``settings``,
``bundle``, ``logs``) onto `installer.engine.verbs`, and ``releases`` onto
`installer.engine.release_verbs`. ``install`` opens the wizard like bare ``embeddington``
(``--yes`` runs it unattended, ``--plan`` prints the read-only plan, and ``--answers FILE`` or
``--answer KEY=VALUE`` applies answers to that plan: just-do-it work runs, the rest waits
in Pending; ``--plan`` wins over both). With no subcommand it opens the wizard on a
terminal and prints the status report anywhere else.
``install`` with answers, and ``update``, take ``--background``: the run goes on in a process
of its own, and ``status`` says how it is going (`installer.background`).
``update`` and ``start`` with no terminal on stdin run unattended, exactly as with ``--yes``.

Which front end opens (bare ``embeddington``, and ``install`` with no plan or answers flags)
is `installer.tui.choose_front_end`'s call: the Textual app (on the control center once this
clone is installed, on the install flow otherwise), the plain wizard, or the status report.
``--plain`` (or ``EMBEDDINGTON_PLAIN=1``) forces the wizard. Textual is imported only on the
app's own path, so the command still works where it isn't installed. When the person chose to
uninstall in the app, ``embeddington uninstall`` runs once the app has closed.

``--json`` output is exactly one JSON document on stdout, with no banner and no markup.
That holds when a step prints, streams or raises: a SetupError becomes the verb's error
document, and anything else becomes an EMB-99 one (the traceback goes to stderr).
``update --json`` and ``start --json`` run the same flow with its words on stderr and print
the result as one document.
"""

import argparse
import contextlib
import importlib
import json
import os
import signal
import sys
import termios

from installer import cli, runner, status, stopping, ui
from installer.engine import bundle, jsonout


def _log_lines(text):
    """argparse type for ``logs --lines``: a whole number from 1 to the cap."""
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if not 1 <= value <= bundle.MAX_LOG_LINES:
        raise argparse.ArgumentTypeError(f"must be between 1 and {bundle.MAX_LOG_LINES}")
    return value


def _build_parser():
    parser = argparse.ArgumentParser(prog="embeddington")
    parser.add_argument(
        "--plain", action="store_true", help="use the plain text wizard, not the app"
    )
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
        p.add_argument("--json", action="store_true", help="print one JSON result document")
        if name == "update":
            p.add_argument(
                "--background",
                action="store_true",
                help="run it on its own, as --yes; embeddington status says how it is going",
            )
    p = sub.add_parser("stop", help="stop the containers (your data stays)")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p = sub.add_parser("uninstall", help="remove embeddington (asks before deleting anything)")
    p.add_argument("--yes", action="store_true", help="unattended: skips the plain questions")
    p.add_argument(
        "--really-delete-data",
        action="store_true",
        help="with --yes, also delete your data (otherwise a person types a word to confirm)",
    )
    p = sub.add_parser("install", help="install embeddington (or show the plan first)")
    # SUPPRESS keeps a --plain given before ``install`` from being reset by the subparser.
    p.add_argument(
        "--plain",
        action="store_true",
        default=argparse.SUPPRESS,
        help="use the plain text wizard, not the app",
    )
    p.add_argument("--yes", action="store_true", help="unattended: defaults everywhere, no prompts")
    p.add_argument("--plan", action="store_true", help="show what would happen; change nothing")
    p.add_argument(
        "--background",
        action="store_true",
        help="with --answers or --answer: run it on its own; embeddington status follows it",
    )
    p.add_argument(
        "--answers", metavar="FILE", help="apply the answers in this JSON file to the plan"
    )
    p.add_argument(
        "--answer",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="answer one question of the plan; repeat for more",
    )
    p.add_argument(
        "--json", action="store_true", help="with --plan or --answers: print one JSON document"
    )
    p = sub.add_parser("errors", help="show the most recent errors, newest first")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p = sub.add_parser("history", help="show recent installs and updates, newest first")
    p.add_argument("--limit", type=int, default=30, help="most runs to show (default 30)")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p = sub.add_parser("news", help="see which newer version is out and what it brings")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p = sub.add_parser("metrics", help="show graph, container and volume numbers")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p = sub.add_parser("propose", help="put a change in Pending for a person to approve")
    p.add_argument("kind", help="the change, e.g. path-entry")
    p.add_argument("params", nargs="*", metavar="key=value", help="the change's settings")
    p.add_argument("--why", default="", help="why the change is wanted")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p = sub.add_parser("pending", help="list the changes waiting for your OK")
    p.add_argument("--all", action="store_true", help="include approved and rejected ones")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p = sub.add_parser("approve", help="review a waiting change and apply it (needs a terminal)")
    p.add_argument("id", help="the id from embeddington pending")
    p = sub.add_parser("reject", help="drop a waiting change without applying it")
    p.add_argument("id", help="the id from embeddington pending")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p = sub.add_parser("settings", help="show your settings, or change one")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p.add_argument("--yes", action="store_true", help="unattended: waiting changes stay waiting")
    actions = p.add_subparsers(dest="settings_action")
    q = actions.add_parser("set", help="change a setting: settings set KEY VALUE")
    q.add_argument("key", help="the setting, e.g. ui.theme")
    q.add_argument("value", help="the new value")
    # SUPPRESS keeps a flag given before ``set`` from being reset by the subparser.
    q.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print JSON")
    q.add_argument("--yes", action="store_true", default=argparse.SUPPRESS, help="unattended")
    _add_releases_parser(sub)
    p = sub.add_parser(
        "bundle", help="write one file to hand your own Claude when something breaks"
    )
    p.add_argument(
        "--no-copy", action="store_true", help="don't copy the file's text to the clipboard"
    )
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p = sub.add_parser("logs", help="show recent container logs, with secrets masked")
    p.add_argument("--service", choices=bundle.SERVICES, help="one service (default: all three)")
    p.add_argument(
        "--lines",
        type=_log_lines,
        default=bundle.DEFAULT_LOG_LINES,
        help=f"lines per service, 1 to {bundle.MAX_LOG_LINES} (default {bundle.DEFAULT_LOG_LINES})",
    )
    p.add_argument("--json", action="store_true", help="print one JSON document")
    return parser


def _add_releases_parser(sub):
    """``releases`` and its actions: list, add, drop, migrate, default and pin."""
    p = sub.add_parser("releases", help="see, add, drop and choose releases")
    p.add_argument("--json", action="store_true", help="print one JSON document")
    p.add_argument("--yes", action="store_true", help="unattended: changes wait in Pending")
    actions = p.add_subparsers(dest="releases_action")
    shown = [actions.add_parser("list", help="the releases this install holds and can add")]
    q = actions.add_parser("add", help="add a release (shows what it will do first)")
    q.add_argument("name", help="the release, e.g. zurich")
    shown.append(q)
    q = actions.add_parser("drop", help="drop a release (shows what it will do first)")
    q.add_argument("name", help="a release this install holds")
    shown.append(q)
    q = actions.add_parser(
        "migrate", help="move a single-release install to per-release feeds, or undo that"
    )
    q.add_argument(
        "--releases",
        default="all",
        help="all (the default), or release names joined by commas, e.g. pdf-legacy,zurich",
    )
    q.add_argument("--undo", action="store_true", help="put the single-release install back")
    shown.append(q)
    for q in shown[1:]:
        q.add_argument("--dry-run", action="store_true", help="show the preview, change nothing")
    q = actions.add_parser("default", help="choose the release searches use by default")
    q.add_argument("name", help="a held release, or current to follow the newest one")
    shown.append(q)
    q = actions.add_parser("pin", help="keep a release on its own feed, or --off to follow")
    q.add_argument("name", help="a held release")
    q.add_argument("--off", action="store_true", help="follow the current release again")
    shown.append(q)
    # SUPPRESS keeps a flag given before the action from being reset by its subparser.
    for q in shown:
        q.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="JSON")
        q.add_argument("--yes", action="store_true", default=argparse.SUPPRESS, help="unattended")


def _answering(args):
    """True for ``install --answers FILE`` or ``install --answer KEY=VALUE``."""
    return args.command == "install" and bool(args.answers or args.answer)


def _parse(argv):
    """Parse ``argv``; flags that make no sense together are a usage error (2)."""
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.command == "install" and args.background:
        if args.plan:
            parser.error("--background doesn't go with --plan")
        if not _answering(args):
            parser.error("--background goes with --answers or --answer")
    if args.command == "install" and args.json and not (args.plan or _answering(args)):
        parser.error("--json goes with --plan or --answers")
    return args


# Subcommands handled by installer.engine.verbs, and the handler for each.
ENGINE_VERBS = {
    "stop": "stop_verb",
    "errors": "errors_verb",
    "history": "history_verb",
    "news": "news_verb",
    "metrics": "metrics_verb",
    "propose": "propose_verb",
    "pending": "pending_verb",
    "approve": "approve_verb",
    "reject": "reject_verb",
    "settings": "settings_verb",
    "releases": "releases_verb",
    "bundle": "bundle_verb",
    "logs": "logs_verb",
}


# Engine verbs whose handler lives in a module of its own, not installer.engine.verbs.
_VERB_MODULES = {"releases": "installer.engine.release_verbs"}


def _stdin_is_terminal():
    """True when a person could answer a prompt: stdin is a terminal."""
    return sys.stdin is not None and sys.stdin.isatty()


def _front_end(args):
    """Which front end this run gets: ``tui``, ``plain`` or ``status``.

    Args:
        args: The parsed arguments (``plain`` is the ``--plain`` flag).

    Returns:
        What `installer.tui.choose_front_end` says for this terminal, environment and flag.
    """
    from installer import tui

    return tui.choose_front_end(
        plain_flag=bool(getattr(args, "plain", False)),
        env=os.environ,
        stdin_tty=sys.stdin is not None and sys.stdin.isatty(),
        stdout_tty=sys.stdout is not None and sys.stdout.isatty(),
        textual_ok=tui.textual_available(),
    )


def _from_now_on(input_fn):
    """``input_fn``, but nothing typed before the first question can answer it.

    The app's last readings and the list of what there is can take a minute. What is typed
    meanwhile waits in the terminal, and is thrown away once the first question is there.
    """
    asked = False

    def ask():
        nonlocal asked
        if not asked and _stdin_is_terminal():
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
        asked = True
        return input_fn()

    return ask


def _run_app(repo_root, *, start, console, deps, input_fn):
    """Run the Textual app on the real machine and return its exit code.

    Textual is imported here, so only a run that opens the app needs it. An app that ends with
    `installer.tui.app.UNINSTALL` is followed by ``embeddington uninstall``, exactly as typed: the
    app removes nothing, and no yes given there counts.

    Args:
        repo_root: The clone root.
        start: ``"install"`` to open on the install flow, or None to open on the control
            center when this clone is installed and on the install flow when it isn't.
        console / deps / input_fn: What `main` was given, for the uninstall.

    Returns:
        The app's exit code (0 when it quit the ordinary way), or the uninstall's.
    """
    from installer.engine.context import EngineContext
    from installer.tui.app import UNINSTALL, EmbeddingtonApp
    from installer.tui.bridge import Bridge, BridgeError
    from installer.tui.flows import FlowRunner

    bridge = Bridge(EngineContext.production(repo_root))
    if start is None:
        try:
            start = "control" if bridge.installed() else "install"
        except BridgeError:
            start = "install"
    app = EmbeddingtonApp(bridge, FlowRunner(), start=start)
    # Textual leaves its handlers for these in place. At one of the questions, Ctrl-Z and `fg`
    # would then start the app's screen again.
    before = {s: signal.getsignal(s) for s in (signal.SIGTSTP, signal.SIGCONT)}
    if app.run() != UNINSTALL or app.return_code:
        return app.return_code or 0
    for s, handler in before.items():
        signal.signal(s, handler)
    return main(["uninstall"], console=console, deps=deps, input_fn=_from_now_on(input_fn))


def _json_kind(args):
    """The ``kind`` of the document ``args``' verb prints under ``--json``."""
    if args.command == "install":
        return "install-plan" if args.plan else "install-result"
    if args.command == "settings":
        return "settings-set" if args.settings_action == "set" else "settings"
    if args.command == "releases":
        return "releases" if args.releases_action in (None, "list") else "release-change"
    if args.command in ("update", "start", "stop"):
        return f"{args.command}-result"
    return args.command


def main(argv=None, *, console=None, deps=None, input_fn=input):
    """Entry point for the ``embeddington`` console script.

    Under ``--json`` an exception that escapes a verb still prints one document, on
    stdout: the verb's error document (EMB-99 unless it was a SetupError), exit code 1.
    A verb that is stopped (Ctrl-C, SIGTERM, SIGHUP) prints none: see `installer.stopping`.

    Args:
        argv: arguments excluding the program name (default: sys.argv).
        console: a rich Console, or None for the production one.
        deps: the step-function bundle (see `installer.cli._production_deps`), or None for
            the real one. The injection seam tests use.
        input_fn: prompt reader.

    Returns:
        The process exit code.
    """
    args = _parse(argv)
    console = ui.make_console() if console is None else console
    return stopping.run(lambda: _answer(args, console, deps, input_fn))


def _answer(args, console, deps, input_fn):
    """Run the verb; under ``--json`` a failure that escapes it becomes its document."""
    repo_root = cli._repo_root()
    try:
        return _dispatch(args, console, repo_root, deps, input_fn)
    except Exception as exc:  # noqa: BLE001 - --json promises one document, whatever happened
        if not getattr(args, "json", False):
            raise
        from installer.engine import verbs
        from installer.engine.context import EngineContext

        try:
            ctx = EngineContext.production(repo_root, json_mode=True)
        except Exception:  # noqa: BLE001 - report the first failure, not this one
            ctx = None
        return verbs.unexpected_failure(args, ctx, exc, _json_kind(args))


def _dispatch(args, console, repo_root, deps, input_fn):
    """Run the verb ``args`` names; `main` wraps this so ``--json`` always gets a document."""

    def get_deps(unattended=False):
        # _engine_context reads args.yes when a step proposes a change, so ``None`` won't do.
        if deps is not None:
            return deps
        return cli._production_deps(repo_root, argparse.Namespace(yes=unattended), runner.run)

    if getattr(args, "background", False):
        from installer.engine import verbs
        from installer.engine.context import EngineContext

        ctx = EngineContext.production(repo_root, assume_yes=True, json_mode=args.json)
        if args.command == "update":
            return verbs.update_background_verb(args, ctx)
        return verbs.install_background_verb(args, ctx)

    if args.command == "install" and args.plan:
        from installer.engine import verbs
        from installer.engine.context import EngineContext

        ctx = EngineContext.production(repo_root, json_mode=args.json)
        return verbs.install_verb(args, ctx)

    if _answering(args):
        from installer.engine import verbs
        from installer.engine.context import EngineContext

        ctx = EngineContext.production(repo_root, assume_yes=True, json_mode=args.json)
        return verbs.install_answers_verb(args, ctx, deps=deps)

    if args.command == "install":
        if not args.yes and _front_end(args) == "tui":
            return _run_app(
                repo_root, start="install", console=console, deps=deps, input_fn=input_fn
            )
        return cli.main(
            ["--yes"] if args.yes else [], console=console, deps=deps, input_fn=input_fn
        )

    if args.command in ENGINE_VERBS:
        from installer.engine import verbs
        from installer.engine.context import EngineContext

        ctx = EngineContext.production(
            repo_root,
            assume_yes=getattr(args, "yes", False),
            json_mode=getattr(args, "json", False),
        )
        module = verbs
        if args.command in _VERB_MODULES:
            module = importlib.import_module(_VERB_MODULES[args.command])
        handler = getattr(module, ENGINE_VERBS[args.command])
        if args.command == "stop":
            return handler(args, ctx, get_deps=get_deps)
        return handler(args, ctx)

    if args.command in (None, "status"):
        if args.command is None:
            front_end = _front_end(args)
            if front_end == "tui":
                return _run_app(
                    repo_root, start=None, console=console, deps=deps, input_fn=input_fn
                )
            if front_end == "plain":
                return cli.main([], console=console, deps=deps, input_fn=input_fn)
        as_json = getattr(args, "json", False)
        # Steps may print or stream; under --json that must not reach stdout.
        quiet = jsonout.stdout_to_stderr() if as_json else contextlib.nullcontext()
        with quiet:
            report = status.collect_status(get_deps(), run=runner.run, repo_root=repo_root)
        if as_json:
            print(json.dumps(report, indent=2))
        else:
            status.render_status(console, report)
        return 0

    flags = {
        "check": "--check",
        "update": "--update",
        "start": "--start",
        "uninstall": "--uninstall",
    }
    forwarded = [flags[args.command]]
    flow_json = args.command in ("update", "start") and args.json
    if flow_json:
        from installer.engine import verbs
        from installer.engine.context import EngineContext

        ctx = EngineContext.production(repo_root, assume_yes=args.yes, json_mode=True)
    if args.command == "check" and args.json:
        forwarded.append("--json")
    unattended = getattr(args, "yes", False)
    if args.command in ("update", "start") and not unattended and not _stdin_is_terminal():
        # Nobody can answer a prompt (Claude runs `embeddington start` this way), and a
        # prompt would end in EOFError. Unattended mode's guarantees apply instead: no
        # runtime install, no shell-profile edit, nothing touched in Claude Desktop.
        note = "[dim]No terminal to answer questions, so this runs unattended (as --yes).[/dim]"
        (ctx.console if flow_json else console).print(note)
        unattended = True
    if unattended:
        forwarded.append("--yes")
    if args.command == "uninstall" and args.really_delete_data:
        forwarded.append("--really-delete-data")
    if flow_json:
        return verbs.flow_json_verb(
            args,
            ctx,
            kind=f"{args.command}-result",
            argv=forwarded,
            deps=deps,
            get_deps=lambda: get_deps(unattended),
            input_fn=input_fn,
        )
    return cli.main(forwarded, console=console, deps=deps, input_fn=input_fn)


if __name__ == "__main__":
    raise SystemExit(main())
