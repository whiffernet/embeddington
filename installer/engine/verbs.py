"""Handlers for the engine's ``embeddington`` verbs (argparse namespace -> exit code)."""

import contextlib
import json
import os
import sys
from dataclasses import asdict
from pathlib import Path

from installer import background, docker_case, docker_probe, path_shim, ui
from installer.engine import (
    bundle,
    cards,
    code_news,
    display,
    history,
    jsonout,
    metrics,
    pending,
    plan,
    progress,
    settings,
)
from installer.engine.levels import Route
from installer.errors import Evidence, SetupError

# What a background run is started with: this Python itself, never a shell (a shell would hand
# the run's lock on to what it starts). -P: an `installer` folder where the caller stands must
# not run instead.
BACKGROUND_COMMAND = (sys.executable, "-P", "-m", "installer.command")


def _say(ctx, text):
    display.say(ctx.console, text)


# Document kinds that write nothing, a failure included: plan mode is read-only, so its
# error card goes in the document (or on screen) and never into errors.jsonl.
_UNRECORDED = frozenset({"install-plan"})


def _fail(ctx, args, err, kind):
    """Record an error card, show it (as JSON under ``--json``), and return exit 1.

    The card is not recorded for plan mode (``install-plan``), which writes nothing. The
    error's text can quote a hand-edited pending file, so what a person sees of it is
    `display.clean`; its command is shown as it is or not at all (`ui.show_error`). The card
    and the JSON keep the raw text.
    """
    if kind not in _UNRECORDED:
        cards.record(ctx.state_dir(), err, flow=kind, at=ctx.now().isoformat(timespec="seconds"))
    if getattr(args, "json", False):
        jsonout.emit({"schema": 1, "kind": kind, "error": cards.card(err)})
    else:
        said, fix = display.clean(err.friendly), display.clean(err.fix)
        ui.show_error(ctx.console, SetupError(err.code, said, fix, fix_command=err.fix_command))
    return jsonout.EXIT_FAILED


def unexpected_failure(args, ctx, exc, kind):
    """Report an exception nobody expected as one EMB-99 document (``--json`` runs only).

    A SetupError keeps its own code; anything else becomes EMB-99, whose text names only
    the exception's type. Either way the card is recorded (except in plan mode, which
    writes nothing) and printed as ``{"schema": 1, "kind": kind, "error": card}``, and
    the exit code is 1.

    Args:
        args: Parsed arguments (``json`` is set).
        ctx: The EngineContext, or None when even building it failed (nothing is recorded).
        exc: The exception.
        kind: The verb's document kind.

    Returns:
        1.
    """
    err = exc if isinstance(exc, SetupError) else cards.unexpected_error(exc)
    if ctx is None:
        jsonout.emit({"schema": 1, "kind": kind, "error": cards.card(err)})
        return jsonout.EXIT_FAILED
    return _fail(ctx, args, err, kind)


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


def _cell(value):
    """A history field as safe one-line table text (the file is hand-editable)."""
    return display.escaped(display.one_line(value, limit=40))


def history_verb(args, ctx):
    """Show recent installs and updates, newest first.

    Args:
        args: Parsed arguments: ``limit`` (most runs), ``json``.
        ctx: The EngineContext.

    Returns:
        Exit code 0.
    """
    runs = history.read(ctx.state_dir(), limit=max(args.limit, 0))
    if args.json:
        jsonout.emit({"schema": 1, "kind": "history", "runs": runs})
        return jsonout.EXIT_OK
    if not runs:
        _say(ctx, "No runs recorded.")
        return jsonout.EXIT_OK
    from rich.table import Table

    table = Table(show_header=True, header_style="bold")
    for col in ("When", "Flow", "Result", "Seconds", "Who", "Vectors", "Entities"):
        table.add_column(col)
    for r in runs:
        if r.get("ok"):
            codes = r.get("warnings")
            told = ", ".join(map(str, codes)) if isinstance(codes, list) else ""
            result = f"OK, {told}" if told else "OK"
        else:
            result = "stopped" if r.get("stopped") else f"FAILED {r.get('code') or ''}".strip()
        table.add_row(
            _cell(r.get("at", "")),
            _cell(r.get("flow", "")),
            _cell(result),
            _cell(r.get("seconds", "")),
            _cell(r.get("actor", "")),
            "" if r.get("points") is None else _cell(r["points"]),
            "" if r.get("entities") is None else _cell(r["entities"]),
        )
    ctx.console.print(table)
    return jsonout.EXIT_OK


def news_verb(args, ctx):
    """Say which newer version is out and what it brings.

    Args:
        args: Parsed arguments: ``json``.
        ctx: The EngineContext.

    Returns:
        Exit code 0, or 1 when that couldn't be looked up.
    """
    try:
        doc = asdict(code_news.look(ctx))
    except SetupError as err:
        return _fail(ctx, args, err, "news")
    if args.json:
        jsonout.emit({"schema": 1, "kind": "news", **doc})
        return jsonout.EXIT_OK
    update = path_shim.person_command("update", env=ctx.env)
    for line in code_news.told(doc, get_it=update, env=ctx.env):
        _say(ctx, line)
    return jsonout.EXIT_OK


def _size(n):
    """Bytes as a short human string, or ``unknown`` when the runtime gave none."""
    if n is None:
        return "unknown"
    value = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1000 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1000
    return "unknown"  # unreachable


def metrics_verb(args, ctx):
    """Show graph, container and volume numbers; an unreadable section says why.

    Args:
        args: Parsed arguments: ``json``.
        ctx: The EngineContext.

    Returns:
        Exit code 0, even when some sections are unavailable.
    """
    quiet = jsonout.stdout_to_stderr() if args.json else contextlib.nullcontext()
    with quiet:
        doc = metrics.collect(ctx)
    if args.json:
        jsonout.emit(doc)
        return jsonout.EXIT_OK
    from rich.table import Table

    def table(title, *cols):
        t = Table(title=title, show_header=True, header_style="bold")
        for col in cols:
            t.add_column(col)
        return t

    if doc["graph"] is not None:
        t = table("Graph", "Release", "Vectors", "Entities", "Edges", "Top entity types")
        for g in doc["graph"]:
            top = ", ".join(f"{display.one_line(k, limit=30)} {n}" for k, n in g["types"][:3])
            t.add_row(
                display.escaped(g["release"] or "(single release)"),
                str(g["points"]),
                str(g["entities"]),
                str(g["edges"]),
                display.escaped(top),
            )
        ctx.console.print(t)
    if doc["services"] is not None:
        t = table("Containers", "Service", "State", "Memory", "CPU")
        for s in doc["services"]:
            mem = "" if s["mem_used_bytes"] is None else _size(s["mem_used_bytes"])
            cpu = "" if s["cpu_percent"] is None else f"{s['cpu_percent']:.1f}%"
            t.add_row(s["name"], s["state"], mem, cpu)
        ctx.console.print(t)
    if doc["volumes"] is not None:
        t = table("Volumes", "Volume", "Size")
        for v in doc["volumes"]:
            t.add_row(display.escaped(v["name"]), "—" if v["bytes"] is None else _size(v["bytes"]))
        ctx.console.print(t)
    if doc["disk_free_bytes"] is not None:
        _say(ctx, f"Free disk: {_size(doc['disk_free_bytes'])}")
    for section, card in doc["unavailable"].items():
        _say(ctx, f"{section}: unavailable. [{card['code']}] {card['summary']} {card['fix']}")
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
    left = [] if waiting else pending.left_out(ctx, proposal.kind, proposal.params)
    if args.json:
        document = {"schema": 1, "kind": "propose", "proposal": proposal.public()}
        jsonout.emit({**document, "left_out": left} if left else document)
    elif waiting:
        _say(ctx, proposal.preview.get("title", proposal.kind))
        _say(ctx, f"waiting for you: {path_shim.approve_command(proposal.id, ctx.env)}")
    else:
        _say(ctx, pending.already_done(proposal.kind, left))
    return jsonout.EXIT_WAITING if waiting else jsonout.EXIT_OK


def _approve_with(ctx, proposal):
    """The command a person approves ``proposal`` with; None once it is decided."""
    if proposal.status != "pending":
        return None
    return path_shim.approve_command(proposal.id, ctx.env)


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
        changes = [{**p.public(), "approve_with": _approve_with(ctx, p)} for p in found]
        jsonout.emit({"schema": 1, "kind": "pending", "pending": changes})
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
        return _fail(
            ctx, args, err, "settings-set" if args.settings_action == "set" else "settings"
        )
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
                "note": out.note,
            }
        )
    elif waiting:
        _say(ctx, f"{out.key} will become {out.value} once you approve it.")
        _say(ctx, f"waiting for you: {path_shim.approve_command(out.proposal_id, ctx.env)}")
    else:
        _say(ctx, f"{out.key} is now {out.value}.")
        if out.note:
            _say(ctx, out.note)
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


def _checked_answers(args, ctx):
    """The install plan and the answers given to it, checked (EMB-73 when they don't fit)."""
    doc = plan.build_install_plan(ctx, launcher=False, for_a_run=True)
    path = Path(args.answers) if args.answers else None
    return doc, plan.parse_answers(doc, args.answer, path)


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
        (EMB-73 for answers that don't fit the plan, EMB-94 beside another run).
    """
    failure = None
    quiet = jsonout.stdout_to_stderr() if args.json else contextlib.nullcontext()
    with quiet:
        try:
            # Held here too: the last steps come after the wizard, which holds it for itself.
            with background.in_front(ctx.state_dir(), ctx.env, "install"):
                doc, answers = _checked_answers(args, ctx)
                result = plan.apply_install(
                    ctx,
                    doc,
                    answers,
                    deps=deps,
                    on_step=progress.from_env(ctx.env, now=ctx.now),
                    kept=args.answers == str(background.answers_kept(ctx.state_dir())),
                )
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


def install_background_verb(args, ctx):
    """Check the answers, then install in a process of its own (``--background``).

    With a run already going, that is all it says, whatever the answers: a plan made in the
    middle of an install asks other things. Otherwise the answers are checked here as
    `install_answers_verb` checks them, so a wrong one starts nothing. The run reads its own
    copy of what was answered, so the answers file may change or go afterwards.

    Args:
        args: Parsed arguments: ``answers`` (a JSON file or None), ``answer`` (a list of
            ``key=value``), ``json``.
        ctx: The EngineContext.

    Returns:
        0 when started or already going, 1 on an error card (EMB-73 for answers that don't
        fit the plan, EMB-99 when it can't be started).
    """
    going = background.going(ctx.state_dir())
    if going is not None:
        return _say_started(args, ctx, going)
    failure = None
    quiet = jsonout.stdout_to_stderr() if args.json else contextlib.nullcontext()
    with quiet:
        try:
            _, answers = _checked_answers(args, ctx)
            plan.check_folder(ctx, answers, answers.given)
            # Only what was answered: the run tells its own defaults from answers. What this
            # shell doesn't ask stays in, as the next one may, and the run says it left it out.
            given = {k: v for k, v in answers.items() if k in answers.given} | answers.left_out
            if "install_dir" in given:  # it may be relative to the folder this shell is in
                given["install_dir"] = str(ctx.repo_root)
            copy = background.answers_kept(ctx.state_dir())

            def keep(_place):
                with os.fdopen(background.fresh(copy), "w", encoding="utf-8") as f:
                    json.dump(given, f)

            command = [*BACKGROUND_COMMAND, "install", "--answers", str(copy), "--json"]
            started = background.start(ctx, "install", command, prepare=keep)
        except SetupError as err:
            failure = err
    if failure is not None:
        return _fail(ctx, args, failure, "install-result")
    return _say_started(args, ctx, started)


def update_background_verb(args, ctx):
    """Start ``update --yes`` in a process of its own (``--background``).

    Args:
        args: Parsed arguments: ``json``.
        ctx: The EngineContext.

    Returns:
        0 when started or already going, 1 on an error card (EMB-99 when it can't be
        started).
    """
    try:
        command = [*BACKGROUND_COMMAND, "update", "--yes", "--json"]
        started = background.start(ctx, "update", command)
    except SetupError as err:
        return _fail(ctx, args, err, "update-result")
    return _say_started(args, ctx, started)


def stop_background_verb(args, ctx):
    """End the run that is going in the background (``stop --background``). No container stops.

    Args:
        args: Parsed arguments: ``json``.
        ctx: The EngineContext.

    Returns:
        0 when the run has ended or none was going, 1 on an error card (EMB-99 when it is
        still ending after a minute, or can't be stopped).
    """
    state_dir = ctx.state_dir()
    going = background.going(state_dir)
    if going is not None and not args.json:
        _say(
            ctx, f"Stopping the {going['flow'] or 'run'} in the background. This can take a minute."
        )
    try:
        run = background.stop(state_dir)
    except SetupError as err:
        return _fail(ctx, args, err, "stop-result")
    if args.json:
        if run and run.get("result"):  # as `status` has it: without its own, older picture
            run["result"] = {k: v for k, v in run["result"].items() if k != "status"}
        jsonout.emit({"schema": 1, "kind": "stop-result", "ok": True, "run": run})
        return jsonout.EXIT_OK
    if run is None:
        _say(ctx, "No install or update is running in the background. Nothing was stopped.")
        return jsonout.EXIT_OK
    called = f"The {run['flow'] or 'run'}"
    if run["state"] == "finished":
        _say(ctx, f"{called} had ended by itself before it could be stopped.")
        _say(ctx, f"To see how it went, run: {path_shim.own_command('status')}")
        return jsonout.EXIT_OK
    _say(ctx, f"{called} has stopped. The containers were left as they are.")
    if run["go_on_with"]:
        _say(ctx, f"To go on with it, run: {run['go_on_with']}")
    return jsonout.EXIT_OK


def _say_started(args, ctx, started):
    """Print the ``run-started`` document, or the same in two lines; return exit 0."""
    if args.json:
        jsonout.emit(started)
        return jsonout.EXIT_OK
    flow = started["flow"]
    if started["already_running"]:
        going = {"install": "An install", "update": "An update"}.get(flow, "A run")
        _say(ctx, f"{going} is already running in the background, so nothing new was started.")
    else:
        _say(ctx, f"The {flow} has started in the background.")
    _say(ctx, f"To see how it is going, run: {path_shim.own_command('status')}")
    return jsonout.EXIT_OK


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
        # Only now that it failed: whether docker answers at all, and if not, why.
        info = docker_probe.docker_info(ctx.run)
        wrong = "Couldn't read any container logs."
        fix = "Check that the container runtime is running and the stack is up: embeddington start"
        if info.rc != 0:
            case = docker_probe.case_for(ctx, info)
            refused = case.way == docker_case.JOIN_GROUP
            then = "try again" if refused else "run: embeddington start"
            why, fix = docker_case.advice(case, then)
            wrong = f"{wrong} {why}"
        err = SetupError(
            "EMB-21",
            wrong,
            fix,
            evidence=Evidence("docker compose logs", None, tail),
        )
        return _fail(ctx, args, err, "logs")
    if args.json:
        jsonout.emit({"schema": 1, "kind": "logs", "text": text})
    else:
        for line in text.splitlines():
            _say(ctx, line)
    return jsonout.EXIT_OK


def stop_verb(args, ctx, *, deps=None):
    """Stop the containers (``embeddington stop``). Just-do-it: the data stays in its volumes.

    Args:
        args: Parsed arguments: ``json``.
        ctx: The EngineContext.
        deps: The step-function bundle for the status document, or None for the production one.

    Returns:
        0 when stopped, 1 with an error card (EMB-35) when docker couldn't.
    """
    from installer import runlog, stack

    failure = None
    quiet = jsonout.stdout_to_stderr() if args.json else contextlib.nullcontext()
    log = runlog.open_log(ctx.state_dir())  # just-do-it work is logged; never raises
    consumer = ctx.repo_root / "consumer"
    redact = runlog.redactor(lambda: stack._known_passwords(consumer, env=ctx.env))
    try:
        with quiet:
            try:
                stack.compose_stop(runlog.wrap(ctx.run, log, redact=redact), consumer)
                runlog.note(log, "stop: the containers are stopped", redact=redact)
                report = bundle.status_document(ctx, deps=deps) if args.json else None
            except SetupError as err:
                runlog.note(log, f"{err.code} {err.friendly}", redact=redact)
                failure = err
    finally:
        log.close()
    if failure is not None:
        return _fail(ctx, args, failure, "stop-result")
    if args.json:
        jsonout.emit({"schema": 1, "kind": "stop-result", "ok": True, "status": report})
    else:
        _say(ctx, "Stopped. Your data is untouched; embeddington start brings it back.")
    return jsonout.EXIT_OK


def flow_json_verb(args, ctx, *, kind, argv, deps, input_fn):
    """Run ``update`` or ``start`` and print one result document (``--json``).

    The flow runs exactly as without ``--json`` (``--json`` is not forwarded), with its
    words and everything its steps print or stream going to stderr. The document lists the
    errors this run journaled (never those of another one that ran meanwhile), what is
    waiting in Pending, and the status afterwards. An update's also has its
    ``receipt``: what it printed at the end, as plain lines, and empty when it stopped before
    that, and its ``warnings``: cards of what went wrong without making it a failed one. A
    start has only the ``receipt``. One line comes without a receipt too, so that no program
    misses it: that Qdrant has a key now.

    Args:
        args: Parsed arguments.
        ctx: The EngineContext, whose console writes to stderr.
        kind: ``"update-result"`` or ``"start-result"``.
        argv: The arguments for ``installer.cli.main``, without ``--json``.
        deps: The step-function bundle for the flow and the status document, or None for the
            production one.
        input_fn: Prompt reader for the flow.

    Returns:
        1 when the flow returned non-zero or recorded an error card during the run; else 3
        when anything is waiting in Pending; else 0. (Without ``--json`` the flow's own
        code is returned unchanged.)
    """
    from installer import cli

    receipt: list[str] = []
    with jsonout.stdout_to_stderr(), cards.collected() as raised, cards.warned() as warned:
        code = cli.main(
            argv,
            console=ctx.console,
            deps=deps,
            input_fn=input_fn,
            on_step=progress.from_env(ctx.env, now=ctx.now),
            on_receipt=receipt.extend,
        )
        report = bundle.status_document(ctx, deps=deps)
    waiting = [
        {"id": p.id, "title": p.preview.get("title", p.kind)} for p in pending.list_proposals(ctx)
    ]
    if code != 0 or raised:
        exit_code = jsonout.EXIT_FAILED
    elif waiting:
        exit_code = jsonout.EXIT_WAITING
    else:
        exit_code = jsonout.EXIT_OK
    jsonout.emit(
        {
            "schema": 1,
            "kind": kind,
            "ok": exit_code != jsonout.EXIT_FAILED,
            "exit_code": exit_code,
            "receipt": receipt,
            **({"warnings": warned} if kind == "update-result" else {}),
            "errors": raised,
            "pending": waiting,
            "status": report,
        }
    )
    return exit_code
