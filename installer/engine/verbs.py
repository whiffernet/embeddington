"""Handlers for the engine's ``embeddington`` verbs (argparse namespace -> exit code)."""

import contextlib
import sys
from dataclasses import asdict
from pathlib import Path

from installer import ui
from installer.engine import bundle, cards, display, jsonout, pending, plan, settings
from installer.engine.levels import Route
from installer.errors import Evidence, SetupError


def _say(ctx, text):
    display.say(ctx.console, text)


def _fail(ctx, args, err, kind):
    """Record an error card, show it (as JSON under ``--json``), and return exit 1.

    The panel renders Rich markup, and the error's text can quote a hand-edited pending
    file, so it is shown `display.escaped`. The card and the JSON keep the raw text.
    """
    cards.record(ctx.state_dir(), err, flow=kind, at=ctx.now().isoformat(timespec="seconds"))
    if getattr(args, "json", False):
        jsonout.emit({"schema": 1, "kind": kind, "error": cards.card(err)})
    else:
        shown = SetupError(err.code, display.escaped(err.friendly), display.escaped(err.fix))
        ui.show_error(ctx.console, shown)
    return jsonout.EXIT_FAILED


def _parse_params(items):
    """Turn ``["key=value", ...]`` into a dict; ValueError names the bad item."""
    params = {}
    for item in items:
        key, sep, value = item.partition("=")
        if not sep or not key:
            raise ValueError(f"expected key=value, got {item!r}")
        params[key] = value
    return params


def errors_verb(args, ctx):
    """Show recent error cards from the errors journal, newest first.

    Args:
        args: Parsed arguments; ``json`` selects the JSON document.
        ctx: The EngineContext.

    Returns:
        Exit code 0.
    """
    found = cards.recent_cards(ctx.state_dir())
    if getattr(args, "json", False):
        jsonout.emit({"schema": 1, "kind": "errors", "errors": found})
        return jsonout.EXIT_OK
    if not found:
        _say(ctx, "No errors recorded.")
        return jsonout.EXIT_OK
    for c in found:
        when = c["at"] or "unknown time"
        _say(ctx, f"{c['code']}  {when}  {c['summary']}")
    return jsonout.EXIT_OK


def propose_verb(args, ctx):
    """Record a preview-first change in Pending for a person to approve.

    Args:
        args: Parsed arguments: ``kind``, ``params`` (``key=value`` strings), ``why``,
            ``json``.
        ctx: The EngineContext.

    Returns:
        3 when the change is waiting for a person, 0 when it was already done, 1 on an
        error card, 2 for a malformed ``key=value``.
    """
    try:
        params = _parse_params(args.params)
    except ValueError as exc:
        print(f"embeddington propose: {exc}", file=sys.stderr)
        return jsonout.EXIT_USAGE
    try:
        proposal = pending.propose(ctx, args.kind, params, why=args.why)
    except SetupError as err:
        return _fail(ctx, args, err, "propose")
    waiting = proposal.status == "pending"
    if args.json:
        jsonout.emit({"schema": 1, "kind": "propose", "proposal": proposal.public()})
    elif waiting:
        _say(ctx, proposal.preview.get("title", proposal.kind))
        _say(ctx, f"waiting for you: embeddington approve {proposal.id}")
    else:
        _say(ctx, f"Already done: nothing to change for {proposal.kind}.")
    return jsonout.EXIT_WAITING if waiting else jsonout.EXIT_OK


def pending_verb(args, ctx):
    """List the changes waiting for a person, oldest first.

    Args:
        args: Parsed arguments: ``all`` (include resolved ones), ``json``.
        ctx: The EngineContext.

    Returns:
        Exit code 0.
    """
    found = pending.list_proposals(ctx, include_resolved=args.all)
    if args.json:
        jsonout.emit({"schema": 1, "kind": "pending", "pending": [p.public() for p in found]})
        return jsonout.EXIT_OK
    if not found:
        _say(ctx, "Nothing is waiting for you.")
        return jsonout.EXIT_OK
    for p in found:
        line = f"{p.id}  {p.kind}  {p.proposed_by}  {p.proposed_at}  {p.preview.get('title', '')}"
        _say(ctx, line if p.status == "pending" else f"{line}  ({p.status})")
    return jsonout.EXIT_OK


def approve_verb(args, ctx):
    """Review a waiting change on this terminal and apply it on a yes.

    There is no ``--json``: approving always needs a person. Without a terminal the
    refusal sentence goes to stderr.

    Args:
        args: Parsed arguments: ``id``.
        ctx: The EngineContext.

    Returns:
        0 when applied (or already done), 3 when it is still waiting (no terminal, or the
        person said no), 1 on an error card.
    """
    try:
        proposal = pending.approve(ctx, args.id)
    except pending.NeedsPerson as exc:
        print(exc, file=sys.stderr)
        return jsonout.EXIT_WAITING
    except SetupError as err:
        return _fail(ctx, args, err, "approve")
    return jsonout.EXIT_WAITING if proposal.status == "pending" else jsonout.EXIT_OK


def reject_verb(args, ctx):
    """Drop a waiting change without applying it.

    Args:
        args: Parsed arguments: ``id``, ``json``.
        ctx: The EngineContext.

    Returns:
        0 when rejected, 1 on an error card.
    """
    try:
        proposal = pending.reject(ctx, args.id)
    except SetupError as err:
        return _fail(ctx, args, err, "reject")
    if args.json:
        jsonout.emit({"schema": 1, "kind": "reject", "proposal": proposal.public()})
    else:
        _say(ctx, f"Rejected {proposal.id}. Nothing was changed.")
    return jsonout.EXIT_OK


def settings_verb(args, ctx):
    """Show the settings, or change one with ``settings set KEY VALUE``.

    Args:
        args: Parsed arguments: ``settings_action`` (None to list, "set" to change),
            ``key`` and ``value`` for "set", ``json``.
        ctx: The EngineContext.

    Returns:
        0 when shown or done, 3 when a change is waiting for a person, 1 on an error card
        (a settings file that can't be read, a value that isn't allowed).
    """
    try:
        if args.settings_action == "set":
            return _settings_set(args, ctx)
        shown = settings.view(ctx)
    except SetupError as err:
        return _fail(ctx, args, err, "settings")
    if args.json:
        doc = [{**asdict(v), "level": str(v.level)} for v in shown]
        jsonout.emit({"schema": 1, "kind": "settings", "settings": doc})
        return jsonout.EXIT_OK
    for v in shown:
        extra = f"  ({v.evidence})" if v.evidence else ""
        edit = "" if v.changeable else "  [read-only]"
        _say(ctx, f"{v.key}  {v.value}  [{v.source}]{extra}{edit}")
        _say(ctx, f"    {v.label}: {v.help}")
    return jsonout.EXIT_OK


def _settings_set(args, ctx):
    """Handle ``settings set``; SetupErrors propagate to `settings_verb`."""
    out = settings.set_value(ctx, args.key, args.value)
    waiting = out.route is Route.QUEUE
    if args.json:
        jsonout.emit(
            {
                "schema": 1,
                "kind": "settings-set",
                "key": out.key,
                "value": out.value,
                "route": str(out.route),
                "proposal_id": out.proposal_id,
            }
        )
    elif waiting:
        _say(ctx, f"{out.key} will become {out.value} once you approve it.")
        _say(ctx, f"waiting for you: embeddington approve {out.proposal_id}")
    else:
        _say(ctx, f"{out.key} is now {out.value}.")
    return jsonout.EXIT_WAITING if waiting else jsonout.EXIT_OK


def install_verb(args, ctx):
    """Print the read-only install plan (``embeddington install --plan``).

    Only plan mode lives here; ``install`` without ``--plan`` runs the wizard or the
    unattended installer from `installer.command`. Nothing is written on success.

    Args:
        args: Parsed arguments: ``json``.
        ctx: The EngineContext.

    Returns:
        0 when printed, 1 on an error card.
    """
    try:
        doc = plan.build_install_plan(ctx, launcher=False)
    except SetupError as err:
        return _fail(ctx, args, err, "install-plan")
    if args.json:
        jsonout.emit(doc)
    else:
        plan.render_plan(ctx, doc)
    return jsonout.EXIT_OK


def install_answers_verb(args, ctx, *, deps=None):
    """Apply install answers (``embeddington install --answers FILE | --answer KEY=VALUE``).

    Just-do-it work runs at once; every preview-first change is proposed to Pending and
    listed as waiting for you. The receipt goes to the console: stdout normally, stderr
    under ``--json``. Under ``--json`` everything the run prints or streams, a child
    process's output included, goes to stderr, and stdout carries only the one document.

    Args:
        args: Parsed arguments: ``answers`` (a JSON file or None), ``answer`` (a list of
            ``key=value``), ``json``.
        ctx: The EngineContext.
        deps: The wizard's step functions (default: the production ones). Tests inject
            stubs here.

    Returns:
        The result's exit code: 0 done, 3 waiting for a person, 1 failed or an error card
        (EMB-73 for answers that don't fit the plan).
    """
    failure = None
    quiet = jsonout.stdout_to_stderr() if args.json else contextlib.nullcontext()
    with quiet:
        try:
            doc = plan.build_install_plan(ctx, launcher=False)
            path = Path(args.answers) if args.answers else None
            answers = plan.parse_answers(doc, args.answer, path)
            result = plan.apply_install(ctx, doc, answers, deps=deps)
        except SetupError as err:
            failure = err
        else:
            for line in result["receipt"]:
                _say(ctx, line)
    if failure is not None:
        return _fail(ctx, args, failure, "install-result")
    if args.json:
        jsonout.emit(result)
    return result["exit_code"]


def bundle_verb(args, ctx):
    """Write the debug bundle, and copy it to the clipboard unless ``--no-copy``.

    The file is always written (mode 0600, under the state directory). Passwords, tokens
    and keys never reach it; they read ``set (length N)``.

    Args:
        args: Parsed arguments: ``no_copy``, ``json``.
        ctx: The EngineContext.

    Returns:
        0 when written, 1 on an error card (EMB-74).
    """
    try:
        text = bundle.build_bundle(ctx)
        path = bundle.write_bundle(ctx, text)
    except SetupError as err:
        return _fail(ctx, args, err, "bundle")
    copied = False if args.no_copy else bundle.copy_to_clipboard(ctx, text)
    if args.json:
        size = path.stat().st_size
        jsonout.emit(
            {"schema": 1, "kind": "bundle", "path": str(path), "bytes": size, "copied": copied}
        )
        return jsonout.EXIT_OK
    if copied:
        _say(ctx, "The bundle is also on your clipboard.")
    _say(ctx, f"Give this file to your Claude: {path}")
    return jsonout.EXIT_OK


def logs_verb(args, ctx):
    """Show recent container logs, with secrets masked.

    Args:
        args: Parsed arguments: ``service`` (None for all three), ``lines``, ``json``.
        ctx: The EngineContext.

    Returns:
        0 when at least one requested service was read (the rest say why in their
        section), 1 with an error card (EMB-21) when none could be.
    """
    text, readable = bundle.logs_report(ctx, service=args.service, lines=args.lines)
    if not readable:
        tail = "\n".join(text.splitlines()[-20:])
        err = SetupError(
            "EMB-21",
            "Couldn't read any container logs.",
            "Check that Docker is running and the stack is up: embeddington start",
            evidence=Evidence("docker compose logs", None, tail),
        )
        return _fail(ctx, args, err, "logs")
    if args.json:
        jsonout.emit({"schema": 1, "kind": "logs", "text": text})
    else:
        for line in text.splitlines():
            _say(ctx, line)
    return jsonout.EXIT_OK if readable else jsonout.EXIT_FAILED
