"""embeddington-setup entry point: parse flags, thread dependencies, run the flow.

Dependency injection happens at THIS layer: main() builds a deps dict of production
step functions and hands it down, so tests swap any step for a stub. Each step module
stays import-free of the others.
"""

import argparse
import contextlib
import importlib
import json
import os
import pkgutil
import re
import shlex
import shutil
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path

from rich.markup import escape
from rich.text import Text

from consumer import lexical_index, state_paths
from consumer.releases.sizes import human_size
from installer import (
    claude_step,
    container_owner,
    declined,
    desktop,
    disk_room,
    docker_ladder,
    errors,
    import_step,
    install_record,
    mcp_clients,
    mcp_env,
    network_access,
    path_shim,
    port_owner,
    preflight,
    release_choice,
    runlog,
    runner,
    schedule,
    stack,
    state,
    status,
    stopping,
    ui,
    update_record,
    windows_claude,
    windows_side,
)
from installer.cron import cron_line
from installer.engine import release_health


def _state_dir():
    """The machine-global state directory — where the run journal lives."""
    return state_paths.resolve_state_dir(os.environ, Path.home())


def _repo_root():
    """The clone root: this file lives at <root>/installer/cli.py."""
    return Path(__file__).resolve().parent.parent


class _ProposalQueue:
    """Unattended runs' way of leaving a preview-first change for a person.

    ``propose`` queues the change as a Pending proposal and remembers it, so the receipt can
    list what is waiting; ``waiting`` returns those. Nothing here approves or applies
    anything: only a person at a terminal does that, with ``embeddington approve``.
    """

    def __init__(self, build_context):
        """Create the queue.

        Args:
            build_context: Callable returning the EngineContext; called on first use, so a
                run that proposes nothing never builds one.
        """
        self._build_context = build_context
        self._ctx = None
        self._waiting = []

    def _context(self):
        if self._ctx is None:
            self._ctx = self._build_context()
        return self._ctx

    def propose(self, kind, params, why):
        """Queue a change, once per kind and params; a person's earlier "no" stands.

        Args:
            kind: A change kind in the engine's registry.
            params: The change's parameters. A ``schedule-install`` without a ``time`` gets
                the installed, saved or default one.
            why: The reason shown with the proposal.

        Returns:
            The id of the pending proposal (new, or the one already waiting), or None when
            the change is already in place, was rejected, or was turned down when it was
            offered (`declined`).

        Raises:
            SetupError: EMB-72 when the change doesn't fit this machine; EMB-62 when a
                Mac's schedule can't be changed from here.
        """
        from installer.engine import pending, settings

        ctx = self._context()
        if declined.stands(ctx.state_dir(), kind, params):
            return None
        if kind == "schedule-install" and "time" not in params:
            params = {**params, **settings.schedule_install_params(ctx)}
        proposal = pending.propose(ctx, kind, params, why=why, skip_if_rejected=True)
        if proposal.status != "pending":
            return None
        entry = (str(proposal.preview.get("title", proposal.kind)), proposal.id)
        if entry not in self._waiting:
            self._waiting.append(entry)
        return proposal.id

    def kinds_waiting(self):
        """The kinds of all changes in Pending that wait for a person, from any run."""
        from installer.engine import pending

        return {p.kind for p in pending.list_proposals(self._context())}

    def withdraw(self, kind, reason):
        """Take back what waits of a kind that isn't needed any more (`pending.withdraw`).

        Args:
            kind: The change kind.
            reason: Why it isn't needed.
        """
        from installer.engine import pending

        pending.withdraw(self._context(), kind, reason)

    def waiting(self):
        """Return ``[(title, id)]`` for each change this run left waiting for a person."""
        return list(self._waiting)


def _engine_context(repo_root, args, run):
    """The production EngineContext, running commands through the journaled ``run``."""
    import dataclasses

    from installer.engine.context import EngineContext

    ctx = EngineContext.production(repo_root, assume_yes=args.yes)
    return dataclasses.replace(ctx, run=run) if run is not None else ctx


def trust_certificate(console, ctx, *, assume_yes, input_fn, propose):
    """Offer to let the search model's container trust this network's certificate (EMB-36).

    At a terminal the person sees the certificate's name and decides now. Otherwise
    (``--yes``, or no terminal: a "y" piped in is no person) the change is left waiting for
    them. Either way nothing is trusted without their yes.

    Args:
        console: rich Console.
        ctx: The EngineContext.
        assume_yes: True for an unattended run, which never says yes to this.
        input_fn: prompt reader.
        propose: The run's ``propose(kind, params, why) -> id | None``.

    Returns:
        True once the container was rebuilt with the certificate. False when the person
        said no, or there is nothing to offer.

    Raises:
        SetupError: EMB-36, naming the waiting change, when the run left one waiting;
            or the change's own error when applying it failed.
    """
    import dataclasses

    from installer.engine import pending

    kind, why = "company-certificate", "The search model can't download on this network."
    unattended = assume_yes or not ctx.interactive
    try:
        if unattended:
            queued = propose(kind, {}, why)
        else:
            ctx = dataclasses.replace(ctx, console=console, input_fn=input_fn)
            proposal = pending.propose(ctx, kind, {}, why=why)
    except errors.SetupError as exc:
        if exc.code != "EMB-37":
            raise
        console.print(f"[yellow]{exc.friendly}[/yellow] {exc.fix}")
        return False
    if not unattended:
        if proposal.status != "pending":  # trusted already, and still refused
            return False
        return pending.approve(ctx, proposal.id).status == "applied"
    if queued is None:
        return False
    approve = path_shim.approve_command(queued, ctx.env)
    raise errors.SetupError(
        "EMB-36",
        "The search model can't download: this network signs secure traffic with its own "
        "certificate. I've queued trusting it for you to approve.",
        f"Run `{approve}` in your own terminal, then re-run.",
        fix_command=approve,
    )


def _wait_for_services(console, deps, args, input_fn):
    """Wait for the stack; on EMB-36 offer the network's certificate once, and wait again."""
    try:
        deps["wait_for_services"](console)
        return
    except errors.SetupError as exc:
        if exc.code != "EMB-36" or not deps["trust_certificate"](console, args.yes, input_fn):
            raise
    deps["wait_for_services"](console)


class _Kept:
    """A console that also keeps what it prints, as plain lines.

    The receipt is printed through this, so that the lines a program gets are the ones a
    person reads: without markup, one entry per line, without the indent. Headings (`rule`)
    are printed and not kept. `keep` takes a line that a person reads in another form.
    """

    def __init__(self, console):
        self.lines = []
        self._console = console

    def print(self, text, **style):
        """Print ``text`` as the console does, and keep it."""
        self._console.print(text, **style)
        plain = text if style.get("markup") is False else Text.from_markup(text).plain
        self.lines += [line.strip() for line in plain.splitlines() if line.strip()]

    def keep(self, line):
        """Keep a line without printing it."""
        self.lines.append(line)

    def rule(self, title):
        """Print a heading."""
        ui.draw_rule(self._console, title)


def _waiting_section(console, deps):
    """Print the "Waiting for you" section: one line per change an unattended run queued.

    Prints nothing when nothing is waiting, so interactive receipts are unchanged.

    Args:
        console: rich Console.
        deps: the step-function bundle (needs "waiting").
    """
    from installer.engine import display

    items = deps["waiting"]()
    if not items:
        return
    ui.rule(console, "Waiting for you")
    display.say(console, "  Nothing below was changed. Approve each in your own terminal:")
    for title, pid in items:
        display.say(console, f"  {title} — {path_shim.approve_command(pid)}")


def _only_silence(ctx):
    """Whether all that isn't known of a WSL2's nightly schedule is what Windows won't say.

    A crontab that can't be read, or doesn't answer in time, is for `schedule.offer` to show: a
    line in it may still run.
    """
    where = ctx.schedule_where
    return (
        ctx.platform == "wsl2"
        and schedule.unknown(ctx.run, **where) == schedule.place("task-scheduler")
        and not schedule.present(ctx.run, **where)
    )


def offer_nightly(console, ctx, *, assume_yes, input_fn):
    """The wizard's nightly-update step, minding what the person chose before.

    Someone who turned the nightly update off isn't asked again by an unattended run, and
    at a terminal Enter leaves it off (#183). While Windows gives no answer they
    aren't asked there either: the same error would come back with every update. The answer
    is saved, so a later run knows; a Mac's schedule that is only renewed is no answer.

    Args:
        console: rich Console.
        ctx: The EngineContext.
        assume_yes: True for an unattended run, which turns nothing on here.
        input_fn: prompt reader.

    Returns:
        `schedule.offer`'s outcome, or "turned-off" for a run that leaves a turned-off nightly
        update alone.
    """
    from installer.engine import settings

    turned_off = settings.nightly_turned_off(ctx)
    if turned_off and (assume_yes or _only_silence(ctx)):
        return "turned-off"
    outcome = schedule.offer(
        console,
        ctx.run,
        ctx.repo_root,
        assume_yes=assume_yes,
        input_fn=input_fn,
        default=not turned_off,
        person=ctx.interactive,
        **ctx.schedule_where,
    )
    if outcome in ("installed", "installed-cron-down", "installed-next-login"):
        settings.remember(ctx, "updates.enabled", "on")
    elif outcome == "declined":
        settings.remember(ctx, "updates.enabled", "off")
    return outcome


def _queue_schedule(console, deps, outcome):
    """Queue the nightly schedule when an unattended run skipped installing it.

    A Mac whose schedule can't be changed from here (EMB-62) is told why, and the run goes on.

    Args:
        console: rich Console.
        deps: the step-function bundle (needs "propose").
        outcome: offer_nightly's return.

    Returns:
        ``(outcome, waiting)``: the outcome for the receipt ("failed" when the proposal was
        refused), and whether the run now waits for a person about it.
    """
    if outcome != "skipped-unattended":
        return outcome, False
    try:
        proposed = deps["propose"](
            "schedule-install", {}, "Keep embeddington up to date every night."
        )
    except errors.SetupError as err:
        if err.code != "EMB-62":
            raise
        ui.show_error(console, err)
        return "failed", False
    return outcome, proposed is not None  # None: turned down before, or already in place


def _queue_move(console, deps, outcome):
    """Offer a Mac or WSL2 that is still on cron the move to its own scheduler, as a change that
    waits.

    Args:
        console: rich Console.
        deps: the step-function bundle (needs "move_due" and "propose").
        outcome: what the run did with the schedule so far.

    Returns:
        ``(outcome, waiting)``, as `_queue_schedule` does. A refused move leaves a
        "refreshed" outcome as it is: the crontab line was renewed.
    """
    if not deps["move_due"]():
        return outcome, False
    why = (
        "Your Mac skips the nightly update when it is asleep at that time. "
        "macOS's own scheduler catches up."
    )
    if _this_machine()["platform"] == "wsl2":
        why = (
            "WSL2 shuts down when nothing uses it, and then your crontab runs nothing. Windows' "
            "own scheduler starts WSL2 for the update, and is told to run a missed one as soon as "
            "it can."
        )
    try:
        proposed = deps["propose"]("schedule-move", {}, why)
    except errors.SetupError as err:
        if err.code != "EMB-62":
            raise
        ui.show_error(console, err)
        return ("failed" if outcome == "unchanged" else outcome), False
    return outcome, proposed is not None


def _own_edits(ctx, *, pulled=False):
    """What keeps new code out: a person's own edits, or something else.

    Args:
        ctx: The EngineContext.
        pulled: As `edits_change.looked` takes it.

    Returns:
        ``(count, id, why)``: in how many files edits can be set aside, the id of the change
        that waits to do so or None, and what else is in the way and how to solve it or None.
        Without git nothing is known, and what asks this goes on.
    """
    from installer.engine import edits_change, pending

    try:
        files, why_not = edits_change.looked(ctx, pulled=pulled)
    except errors.SetupError:
        return 0, None, None
    waiting = (p.id for p in pending.list_proposals(ctx) if p.kind == edits_change.KIND)
    return (
        len(files),
        next(waiting, None) if files else None,
        " ".join(why_not) if why_not else None,
    )


def _git_pull(ctx):
    """Bring the newest published version, as `pull.newest` does."""
    from installer.engine import pull

    return pull.newest(ctx)


def _left_behind(ctx):
    """The files of a pull that stopped halfway, as `halfway.left_behind` names them."""
    from installer.engine import halfway

    return halfway.left_behind(ctx)


def _finish_halfway(ctx):
    """Bring those files to the newest version, as `halfway.finish` does; how many it were."""
    from installer.engine import halfway

    return halfway.finish(ctx)


def _settle_halfway(ctx, names, since):
    """See that those files are right after the pull, as `halfway.settle` does."""
    from installer.engine import halfway

    return halfway.settle(ctx, names, since)


def _halfway_line(ctx):
    """What `halfway.line` says about an update that stopped, or None."""
    from installer.engine import halfway

    return halfway.line(ctx)


def _unsure_line(ctx):
    """What `halfway.unsure_line` says about files that a stopped update handled, or None."""
    from installer.engine import halfway

    return halfway.unsure_line(ctx)


def _load_the_program():
    """Import every module of this program that an update may use, before it brings new code.

    It runs from the folder that it updates. When a pull stops halfway there, a module that is
    first imported afterwards can be cut off, or of another version than the ones that run.
    """
    import consumer
    import embeddington
    import installer

    def load(package):
        for found in pkgutil.iter_modules(package.__path__, f"{package.__name__}."):
            if found.name == "installer.tui" or found.name.endswith(".__main__"):
                continue  # the app runs an update as a program of its own
            # One that is broken already is a problem only for what needs it.
            with contextlib.suppress(Exception):
                module = importlib.import_module(found.name)
                if found.ispkg:
                    load(module)

    for package in (installer, consumer, embeddington):
        load(package)


def _commit_before(deps):
    """The clone's commit from before this update, also when an older version began it.

    That one has pulled already and handed over (see `installer.handover`). Counted from now,
    nothing would be new, and dependencies that changed would never be installed.

    Args:
        deps: the step-function bundle (needs "git_head" and "git_has_commit").

    Returns:
        The commit, as git names it.
    """
    from installer import handover

    given = os.environ.pop(handover.UPDATED_FROM, "")
    if re.fullmatch("[0-9a-f]{40}", given) and deps["git_has_commit"](given):
        return given
    return deps["git_head"]()


def _finished_halfway(pull, kept, console, deps):
    """After a failed pull: finish what a pull that stopped halfway left, and pull once more.

    Nothing is asked, because only published content is written over published content.

    Args:
        pull: The failed pull's RunResult.
        kept: The `_Kept` console, for the lines a program gets too.
        console: rich Console.
        deps: the step-function bundle (needs "finish_halfway", "git_pull" and "own_edits").

    Returns:
        ``(pull, said)``: the RunResult that counts now, and whether a failed one is explained.
    """
    from installer.engine import halfway

    try:
        if not deps["finish_halfway"]():
            return pull, False
        pull = deps["git_pull"](console)
        if pull.rc == 0:
            return pull, False
        count, _waiting, why = deps["own_edits"](pulled=True)
        if count or why:  # the version that came out in the meantime meets them
            return pull, False
        said = halfway.words(pull)
    except errors.SetupError as err:
        said = err.friendly
    _say_it_stopped(said, kept, console)
    return pull, True


def _say_it_stopped(said, kept, console):
    """Say that the update stopped halfway, with what ``said`` why."""
    update = path_shim.person_command("update")
    line = (
        f"The update stopped halfway: {said}. Settle that, then run `{update}` again; "
        "it goes on where it stopped."
    )
    kept.keep(f"git pull failed: {line}")
    console.print(line, style="yellow", markup=False, emoji=False, soft_wrap=True)


def _settled_halfway(pre, earlier, stopped, kept, console, deps):
    """After a pull that worked: see that what a stopped one left is right, and say so.

    Args:
        pre: The clone's commit before this run's first pull.
        earlier: The files that were left behind before it.
        stopped: Whether this run's first pull failed.
        kept: The `_Kept` console.
        console: rich Console.
        deps: the step-function bundle (needs "settle_halfway").

    Returns:
        False when a file couldn't be put right: the new code isn't all there.
    """
    try:
        other = deps["settle_halfway"](earlier, pre)
    except errors.SetupError as err:
        _say_it_stopped(err.friendly, kept, console)
        return False
    which = "An earlier update" if earlier or not stopped else "The update"
    if other:
        text = f"{which} stopped halfway. {other}"
        kept.print(text, style="yellow", markup=False, emoji=False, soft_wrap=True)
    elif earlier or stopped:
        kept.print(f"{which} stopped halfway. It is finished now.")
    return True


def _said_what_stopped(kept, console, deps, steps):
    """After a failed pull: say what in the clone stopped it, and offer to move a person's edits.

    The offer waits in Pending. Someone who said no to it reads the sentence alone.

    Args:
        kept: The `_Kept` console, whose first line tells a program that the code is still old.
        console: rich Console.
        deps: the step-function bundle (needs "own_edits" and "propose").
        steps: The run's `_Steps`; the open one ends as waiting when the offer waits.

    Returns:
        False when nothing in the clone is known to have stopped it; nothing was printed then.
    """
    from installer.engine import edits_change

    count, _waiting, why = deps["own_edits"](pulled=True)
    if why:
        line = f"git pull failed: {why} Your data is still updated."
        kept.keep(line)
        console.print(line, style="yellow", markup=False, emoji=False, soft_wrap=True)
        return True
    if not count:
        return False
    kind = edits_change.KIND
    try:
        queued = deps["propose"](kind, {}, "These edits keep new code out.")
    except errors.SetupError:  # the clone changed between the two looks
        return False
    except OSError:  # Pending can't be written; the data is still to come
        queued = None
    said = f"{edits_change.keep_out(count)} Your data is still updated."
    kept.keep(f"git pull failed: {said}")
    if queued is None:
        console.print(f"[yellow]{said}[/yellow]")
        return True
    steps.proposed(kind, queued)
    approve, update = path_shim.approve_command(queued), path_shim.person_command("update")
    fix = f"Run `{approve}` to set them aside, then `{update}`."
    # Shown and not journaled: the run goes on, and a journaled card would make it a failed one.
    ui.show_error(console, errors.SetupError("EMB-38", said, fix, fix_command=approve))
    return True


def _take_back_offer(deps):
    """After a pull that worked, withdraw a waiting offer to set edits aside.

    Args:
        deps: the step-function bundle (needs "withdraw").
    """
    from installer.engine import edits_change

    with contextlib.suppress(OSError):  # Pending can't be written; the data is still to come
        deps["withdraw"](edits_change.KIND, "nothing keeps new code out now")


def _this_machine():
    """Where this runs: the keywords that `schedule`'s and `windows_claude`'s functions take.

    `sys.platform` says "linux" on WSL2, where Windows may run the update, so it isn't enough.
    """
    from installer.engine import context

    return {"platform": context.this_platform(), "env": os.environ, "home": Path.home()}


def _move_due(run, repo_root):
    """Whether to offer this machine the move from cron to its own scheduler: where it would work.

    On a Mac that takes someone logged in on the desktop and a clone outside the folders macOS
    keeps from background jobs. On WSL2 it takes a Windows that answers, and whose task nobody
    turned off there.
    """
    from installer.engine import paths

    where = _this_machine()
    if where["platform"] == "wsl2":
        return schedule.can_move(run, env=where["env"])
    return (
        where["platform"] == "darwin"
        and schedule.on_old_cron(run, **where)
        and not paths.protected_folder(repo_root, home=where["home"], platform=where["platform"])
        and schedule.desktop_login(run)
    )


def _is_nightly(repo_root, args):
    """Whether this is the scheduled update of an install: ``--yes`` alone, and nobody waits.

    The line that cron, launchd and Windows run is `cron.update_command`. A person, the app,
    Claude Code and install.sh (which shows the banner itself) can run the same one, and a first
    install does too.
    """
    from installer.engine import levels

    other = args.update or args.start or args.desktop or args.repair or args.uninstall
    if not args.yes or other or args.check or args.moved:
        return False
    if os.environ.get("EMBEDDINGTON_BANNER_SHOWN"):
        return False
    if levels.actor(os.environ, interactive=levels.is_interactive()) != "an unattended run":
        return False
    set_up = (repo_root / "consumer" / ".env").exists()
    return set_up and state.install_recorded(os.environ, Path.home())


def _production_deps(
    repo_root,
    args,
    run=None,
    note=None,
    *,
    propose=None,
    reading=None,
    nobody_waits=False,
):
    """The real step functions, partially applied with production wiring.

    Args:
        repo_root: the clone root.
        args: parsed CLI args.
        run: the subprocess callable every step should use (default: runner.run).
            main() passes a journaled wrapper here — runner.run is the installer's only
            subprocess chokepoint, so threading it through this one parameter puts every
            command the wizard fires into the run log.
        note: callable(str) recording a free line in that same log (default: a no-op).
            Steps whose evidence arrives on stdout — compose's own failure diagnostics —
            have to hand it over explicitly; the run wrapper only keeps a stderr tail.
        propose: callable(kind, params, why) every step proposes a preview-first change
            through (default: the Pending queue). It is bound into the Docker ladder when
            the steps are built, so replacing ``deps["propose"]`` afterwards, or in a copy,
            doesn't reach the ladder: a caller that wants no proposals passes one here
            (``install --answers`` does).
        reading: the `installer.engine.reading.Reading` these steps look for, whose limits
            the stores get too (default: none, and the stores may take as long as they need).
            `run` is its context's.
        nobody_waits: the scheduled update runs these steps (`_is_nightly`). A container runtime
            that is still starting gets longer then, and one that hangs holds nothing up.
    """
    from consumer import writers
    from embeddington.apply import schema_names
    from installer.engine.reading import limited_run

    run = runner.run if run is None else run
    note = (lambda _text: None) if note is None else note

    limit = {} if reading is None else {"timeout": reading.store_seconds}

    def counters():
        password = stack.read_password(repo_root / "consumer" / ".env")
        qdrant = writers.QdrantConsumerWriter.connect(
            import_step.QDRANT_URL, import_step.COLLECTION, **limit
        )
        # Doctor/proof-of-life must count the collections this install's stores are
        # CURRENTLY named for -- a v3 install's entities live in entities_v3, and
        # counting entities_v2 there would report a healthy graph as empty.
        names = schema_names.resolve_schema_names(
            import_step.installed_kg_schema(repo_root / "consumer")
        )
        arango = writers.ArangoConsumerWriter.connect(
            import_step.ARANGO_URL,
            import_step.ARANGO_DB,
            "root",
            password,
            entities=names["entities"],
            relationships=names["relationships"],
            **limit,
        )

        def emptied():
            return import_step.emptied_releases(_state_dir(), qdrant, arango)

        asked = (qdrant.point_count, arango.entity_count, emptied)
        return asked if reading is None else tuple(map(reading.count, asked))

    def detect(console):
        try:
            points, entities, emptied = counters()
        except Exception:
            # Callables that raise, not zeros: detect_state must be able to tell "the
            # stores are empty" from "the stores could not be read".
            def unreadable():
                raise OSError("stores not readable")

            points = entities = emptied = unreadable
        limit = {"docker_seconds": docker_ladder.ASK_SECONDS} if nobody_waits else {}
        # The status document doesn't show the free space, and the app reads it at every refresh:
        # not worth a look at Windows.
        room = {} if reading is not None else {"disk_usage": disk_usage(console)}
        return state.detect_state(
            repo_root, run, points, entities, emptied=emptied, **limit, **room
        )

    told = []  # once a run is enough

    def disk_usage(console):
        """The `shutil.disk_usage` of a step. In WSL2 it says first that it asks Windows.

        A Windows that hangs takes half a minute. Without a console nothing is said.
        """
        where = _this_machine()
        usage = windows_side.disk_usage(run, platform=where["platform"], env=where["env"])

        def asked(path):
            shutil.disk_usage(path)  # raises for a folder that isn't in this Linux: nothing to ask
            if console is not None and where["platform"] == "wsl2" and not told:
                told.append(True)
                console.print("Asking Windows how much disk space is free.")
            return usage(path)

        return asked

    def memory_cap():
        return stack.adaptive_memory_cap(stack.container_memory_bytes(run))

    def run_import(*args_, **kwargs):
        # Every install, repair and update writes through here, the nightly one included.
        port_owner.require_ours(run, runner.http_get, repo_root)
        return import_step.run_import(*args_, **kwargs)

    def proof(_console, *, reported=()):
        try:
            points, entities, emptied = counters()
        except errors.SetupError:
            raise
        except Exception as exc:
            raise errors.SetupError(
                "EMB-44",
                f"Post-import verification could not reach the stores: {exc}",
                "Give the containers a few seconds and re-run embeddington-setup --check.",
                repair=True,
            )

        def troubles():
            return import_step.release_troubles(_state_dir(), emptied)

        return import_step.proof_of_life(points, entities, troubles, reported=reported)

    def run_uninstall_dep(console, assume_yes, really, input_fn):
        from installer import uninstall  # lazy: installer/uninstall.py lands in a later task

        return uninstall.run_uninstall(
            console,
            nightly,
            repo_root,
            assume_yes=assume_yes,
            really_delete_data=really,
            platform=_this_machine()["platform"],
            input_fn=input_fn,
        )

    def schedule_unknown():
        # A Mac has sentences of its own for a crontab it can't read.
        where = _this_machine()
        return "" if where["platform"] == "darwin" else schedule.unknown(nightly, **where)

    def asks_windows():
        where = _this_machine()
        return where["platform"] == "wsl2" and not schedule.windows_not_asked(nightly, **where)

    # A `crontab` that hangs must not hold up a run. The document has limits of its own, and wants
    # to know what ran out of them.
    nightly = run if reading is not None else limited_run(run)

    def known(ask, otherwise):
        return ask() if reading is not None else runner.in_time(ask, otherwise)

    queue = _ProposalQueue(lambda: _engine_context(repo_root, args, nightly))
    propose = queue.propose if propose is None else propose

    return {
        "propose": propose,
        "waiting": queue.waiting,
        "kinds_waiting": queue.kinds_waiting,
        "withdraw": queue.withdraw,
        "detect_state": detect,
        "run_preflight": lambda console: preflight.run_preflight(
            run,
            runner.http_get,
            disk_path=str(repo_root),
            disk_usage=disk_usage(console),
            disk_limits=disk_room.limits(
                disk_room.this_platform(),
                holds_data=disk_room.holds_data(os.environ, Path.home()),
            ),
            running=lambda: state.running_services(run, repo_root),
        ),
        "git_pull": lambda _c: _git_pull(_engine_context(repo_root, args, run)),
        "own_edits": lambda **how: _own_edits(_engine_context(repo_root, args, run), **how),
        "left_behind": lambda: _left_behind(_engine_context(repo_root, args, run)),
        "finish_halfway": lambda: _finish_halfway(_engine_context(repo_root, args, run)),
        "settle_halfway": lambda names, since: _settle_halfway(
            _engine_context(repo_root, args, run), names, since
        ),
        "halfway_line": lambda: _halfway_line(_engine_context(repo_root, args, run)),
        "unsure_line": lambda: _unsure_line(_engine_context(repo_root, args, run)),
        "ensure_docker": lambda console, assume_yes, input_fn: docker_ladder.ensure_docker(
            console,
            run,
            platform=docker_ladder.detect_platform(),
            assume_yes=assume_yes,
            input_fn=input_fn,
            propose=propose,
            wait_seconds=docker_ladder.NIGHTLY_WAIT_SECONDS
            if nobody_waits
            else docker_ladder.WAIT_SECONDS,
        ),
        "ensure_env": lambda _c: stack.ensure_env_file(
            repo_root / "consumer", memory_cap=memory_cap
        ),
        "read_password": lambda _c: stack.read_password(repo_root / "consumer" / ".env"),
        "own_containers": lambda: container_owner.require_own(run, repo_root / "consumer"),
        "compose_up": lambda _c: stack.compose_up(run, repo_root / "consumer", note=note),
        "key_note_told": lambda: stack.key_note_told(repo_root / "consumer"),
        "trust_certificate": lambda console, assume_yes, input_fn: trust_certificate(
            console,
            _engine_context(repo_root, args, run),
            assume_yes=assume_yes,
            input_fn=input_fn,
            propose=propose,
        ),
        "wait_for_stores": lambda console: stack.wait_for_stores(console, runner.http_get),
        "wait_for_services": lambda console: stack.wait_for_services(
            console, runner.http_get, run=run, consumer_dir=repo_root / "consumer"
        ),
        "run_import": run_import,
        "proof_of_life": proof,
        # `how`: what a run from answers asks of `offer_claude_wiring` in WSL2.
        "claude_wiring": lambda console, assume_yes, input_fn, **how: (
            claude_step.offer_claude_wiring(
                console, run, repo_root, assume_yes=assume_yes, input_fn=input_fn, **how
            )
        ),
        "ensure_claude_wiring": lambda console: claude_step.ensure_claude_wiring(
            console, run, repo_root
        ),
        "refresh_windows_claude": lambda on_stop: windows_claude.refresh(
            run, repo_root, on_stop=on_stop, **_this_machine()
        ),
        "windows_claude_told": lambda: windows_claude.told(env=os.environ, home=Path.home()),
        "windows_claude_state": lambda: windows_claude.state(
            run, repo_root, clients=mcp_clients.read_clients(), **_this_machine()
        ),
        "smoke_test_server": lambda: claude_step.smoke_test_server(run, repo_root),
        "registration": lambda: claude_step.registration(run),
        "desktop_status": lambda: desktop.desktop_status(
            Path.home(), sys.platform, mcp_clients.read_clients, repo_root
        ),
        "desktop_server": lambda: desktop.desktop_server(mcp_clients.read_clients, repo_root),
        # `--moved` runs before the new folder is recorded, so this is the old one's answer.
        "desktop_before_move": lambda: desktop.desktop_status(
            Path.home(),
            sys.platform,
            mcp_clients.read_clients,
            install_record.recorded_install_path() or repo_root,
        ),
        # Claude Desktop on an interactive update, and `embeddington-setup --desktop`.
        "has_terminal": lambda: sys.stdin is not None and sys.stdin.isatty(),
        "offer_desktop": lambda console, input_fn: desktop.offer_desktop_wiring(
            console,
            run,
            repo_root,
            assume_yes=False,
            input_fn=input_fn,
            home=Path.home(),
            platform=sys.platform,
            read_clients=mcp_clients.read_clients,
            sleep=time.sleep,
            now=lambda: datetime.now(timezone.utc),
        ),
        "desktop_only": lambda console, input_fn: claude_step.offer_desktop_only(
            console, run, repo_root, input_fn=input_fn
        ),
        "desktop_declined": lambda: desktop.offer_declined(),
        "remember_desktop_decline": lambda: desktop.remember_decline(),
        "install_cron": lambda console, assume_yes, input_fn: offer_nightly(
            console,
            _engine_context(repo_root, args, nightly),
            assume_yes=assume_yes,
            input_fn=input_fn,
        ),
        "refresh_cron": lambda console: schedule.refresh(
            console, nightly, repo_root, **_this_machine()
        ),
        "move_due": lambda: known(lambda: _move_due(nightly, repo_root), False),
        "run_uninstall": run_uninstall_dep,
        "git_head": lambda: run(["git", "-C", str(repo_root), "rev-parse", "HEAD"]).out.strip(),
        "git_has_commit": lambda sha: (
            run(["git", "-C", str(repo_root), "cat-file", "-e", f"{sha}^{{commit}}"]).rc == 0
        ),
        "git_changed_files": lambda pre_sha: (lambda r: r.out.split() if r.rc == 0 else [])(
            run(["git", "-C", str(repo_root), "diff", "--name-only", pre_sha, "HEAD"])
        ),
        "mcp_deps_installed": lambda: mcp_env.mcp_deps_installed(run, repo_root),
        "legacy_mcp_deps": lambda: mcp_env.legacy_mcp_deps(run, repo_root),
        "resync_mcp_deps": lambda _c: mcp_env.ensure_mcp_env(run, repo_root),
        "fastmcp_version": lambda: mcp_env.fastmcp_version(run, repo_root),
        "resync_venv": lambda _c: run(
            # Not .venv/bin/pip: that script can't run once the folder has been moved.
            [str(repo_root / ".venv" / "bin" / "python"), "-P", "-m", "pip", "install"]
            + ["-e", ".[setup]"],
            cwd=repo_root,
            stream=True,
        ),
        "merge_env": lambda _c: stack.merge_env_keys(
            repo_root / "consumer" / ".env",
            {"ARANGO_MEMORY_CAP": memory_cap()},
        ),
        "index_absent": lambda: (
            lexical_index.chunk_text_status(import_step.QDRANT_URL, import_step.COLLECTION)
            == "absent"
        ),
        # One that didn't answer in time may be there, so a run renews it and then says why not.
        "cron_present": lambda: known(lambda: schedule.present(nightly, **_this_machine()), True),
        "cron_time": lambda: known(
            lambda: schedule.installed_time(nightly, **_this_machine()), None
        ),
        "scheduler": lambda: known(
            lambda: schedule.scheduler(nightly, **_this_machine()), "unknown"
        ),
        "schedule_unknown": schedule_unknown,
        "asks_windows": asks_windows,
        "record_install_path": lambda: install_record.record_install_path(repo_root),
        "record_update": lambda mode, pull_ok=None: update_record.record_update(
            repo_root, mode, run, pull_ok=pull_ok
        ),
        "read_update_record": lambda: update_record.read_record(),
        "largest_release_disk": lambda: _largest_release_disk(runner.http_get),
        "network_open": lambda: network_access.open_to_network(run, repo_root / "consumer"),
        "network_notice": lambda: status.ports_notice(
            repo_root / "consumer" / ".env",
            os.environ,
            Path.home(),
            network_access.open_to_network(run, repo_root / "consumer"),
        ),
        "write_shim": lambda: path_shim.write_shim(repo_root, Path.home()),
        "command_target_present": lambda: path_shim.shim_target(repo_root).exists(),
        "offer_path_entry": lambda console, assume_yes, input_fn: path_shim.offer_path_entry(
            console,
            home=Path.home(),
            env=os.environ,
            platform=sys.platform,
            assume_yes=assume_yes,
            input_fn=input_fn,
        ),
    }


def _render_rows(console, results):
    """The rows, then what to do about each one that is only a warning."""
    ui.check_rows(
        console, [(r.name, "warn" if r.ok and r.warn else r.ok, r.detail) for r in results]
    )
    for r in results:
        if r.ok and r.warn and r.fix:
            console.print(f"  [yellow]{r.name}:[/yellow] {escape(r.fix)}")


def _cron_receipt(outcome, repo_root, platform=None, time=None, windows=False):
    """Render the receipt's auto-updates line for an offer_nightly outcome.

    Args:
        outcome: the string offer_nightly returned.
        repo_root: the clone root (for the manual line when not enabled).
        platform: "darwin", "linux" or "wsl2" (default: this machine's).
        time: ``"HH:MM"`` of a schedule that was only renewed or turned on again, or None when it
            isn't known.
        windows: whether Windows runs the updates of this WSL2, so that no crontab line is asked
            for.

    Returns:
        A ready-to-print receipt fragment.
    """
    if outcome in ("installed", "installed-cron-down", "installed-next-login"):
        line = (
            f"  Auto-updates: enabled (daily {time or schedule.cron.DEFAULT_TIME}). "
            "Remove with embeddington-setup --uninstall."
        )
        if outcome == "installed-next-login":
            line += f"\n    {schedule.NEXT_LOGIN}"
        if outcome == "installed-cron-down":
            # Generic-correct: do NOT hardcode a start command — macOS has no `service`,
            # and WSL2 needs more than starting cron. Point at the per-platform notes.
            line += (
                "\n    [yellow]note: no cron daemon detected — the job won't run until cron "
                "is running. See auto-updates on your platform (Linux/macOS/WSL2):[/yellow]\n"
                f"    {errors.docs_url('updates.md', 'auto-updates-on-your-platform')}"
            )
        return line
    if outcome == "turned-off":
        return (
            "  Auto-updates: off, as you chose. To turn them on: "
            "embeddington settings set updates.enabled on"
        )
    if outcome in ("refreshed", "unchanged"):  # a Mac's schedule, or one beside Windows'
        return (
            f"  Auto-updates: on{f' (daily {time})' if time else ''}. To turn them off: "
            "embeddington settings set updates.enabled off"
        )
    if windows or (platform or _this_machine()["platform"]) == "darwin":
        if outcome == "failed":
            return (
                "  Auto-updates: not changed, see the error above. To enable later: "
                "embeddington settings set updates.enabled on"
            )
        return (
            "  Auto-updates: not set up. To enable later: "
            "embeddington settings set updates.enabled on"
        )
    return (
        "  Auto-updates: not set up. To enable later, add this crontab line:\n"
        f"    {cron_line(repo_root)}"
    )


_DESKTOP_RECEIPT = {
    ("extension", True): "connected through its extension",
    ("extension", False): "extension offered, not connected yet — `embeddington status` "
    "shows when it is",
    ("config", True): "connected (through its config file)",
    ("config", False): "in its config file — restart Claude Desktop to load it",
    ("manual", False): "not wired — to do it by hand, follow the steps above",
}


def _desktop_detail(result):
    """The receipt's words for a desktop.DesktopResult.

    A connection whose server the record doesn't name is never claimed as ours. Other
    embeddington entries in Desktop's config are named then: one of them may have answered.
    """
    if result.unsure and result.foreign:
        names = ", ".join(escape(name) for name in result.foreign)
        return (
            f"reached an embeddington server, but you also have {names} — check Claude "
            f"Desktop's settings that {desktop.DESKTOP_KEY} is on"
        )
    if result.unsure:
        return (
            "reached an embeddington server, but I can't tell which one answered — "
            "`embeddington status` shows it after the next connection"
        )
    return _DESKTOP_RECEIPT.get(
        (result.route, result.connected),
        f"not wired this run (to add it later, run: {desktop.OFFER_COMMAND})",
    )


def _claude_receipt(wiring):
    """Render the receipt's Claude lines from a WiringResult.

    Reports what was PROVEN, not what was attempted — the whole point of probing the
    server is that "deps installed" was never evidence it runs. Claude Desktop gets its
    own line whenever it was found.

    Args:
        wiring: the WiringResult the Claude step returned.

    Returns:
        A ready-to-print receipt fragment.
    """
    lines = [_claude_line(wiring)]
    if wiring.inside:
        why = windows_claude.PACKAGES if wiring.deps == "failed" else windows_claude.SERVER
        words = _windows_words(wiring.inside, why)
        lines.append(f"  Claude:    Claude Code inside WSL2: {escape(words)}")
    return "\n".join([*lines, *_windows_lines(wiring.windows)])


def _windows_words(outcome, why, *, by_hand="", again=()):
    """What became of one Claude on Windows, or inside WSL2. None for one that isn't there.

    Args:
        outcome: ``Offered.code``, ``Offered.desktop`` or ``WiringResult.inside``.
        why: ``Offered.why``.
        by_hand: What to say when it couldn't be connected.
        again: The arguments of `embeddington-setup` that offer it again after a no. One that
            wasn't asked about gets ``--repair``, which offers every Claude.
    """
    broken = {
        windows_claude.SERVER: "the server check failed, see EMB-52 above",
        windows_claude.PACKAGES: "the server's packages couldn't be installed, see EMB-51 above",
    }.get(why)
    later = windows_claude.later(*(again if outcome == "declined" else ()))
    if outcome == "current":
        return f"connected already, but {broken}" if broken else "connected already"
    if outcome == "other":
        return (
            f"connected, but to another embeddington or with other settings, and {broken}. To "
            f"connect it to this one once the server works, {later}"
        )
    if outcome == "outdated" and broken:
        return f"out of date, and not repaired, because {broken}. Once the server works, {later}"
    if outcome == "outdated" and why == windows_claude.UNATTENDED:
        return f"out of date. To repair it after your yes, {later}"
    if outcome == "held" and broken:
        return f"not connected, because {broken}. Once the server works, {later}"
    if outcome == "held" and why == windows_claude.UNATTENDED:
        return f"not connected, because that takes your yes. To connect it, {later}"
    return {
        "registered": "connected, in every directory",
        "config": "in its config file; open Claude Desktop again to load it",
        "declined": f"not connected, as you chose. To connect it later, {later}",
        "held": f"not connected, as you chose. To connect it later, {later}",
        "outdated": f"out of date, and left so, as you chose. To repair it later, {later}",
        "by-hand": by_hand,
        "failed": by_hand,
    }.get(outcome)


def _windows_lines(offered):
    """The receipt's lines for the `windows_claude.Offered` of this run, or none."""
    if offered is None:
        return []
    if offered.unseen:
        return [f"  Windows:   {escape(windows_claude.silence_line(offered.unseen))}"]
    code = _windows_words(
        offered.code,
        offered.why,
        by_hand="not connected: in Windows, run what is shown above",
    )
    on_desktop = _windows_words(
        offered.desktop,
        offered.why,
        by_hand="not connected: see the error above",
        again=("--desktop",),
    )
    said = ((windows_claude.CODE, code), (windows_claude.DESKTOP, on_desktop))
    lines = [f"{name}: {words}" for name, words in said if words]
    lines += [f"{says}." for says in offered.folders]
    return [f"  Windows:   {escape(line)}" for line in lines]


def _claude_line(wiring):
    """The receipt's lines for Claude on this system."""
    if wiring.deps == "no-claude" and wiring.windows is not None:
        return "  Claude:    not found in this Linux system"
    if wiring.deps == "no-claude":
        return (
            "  Claude:    neither Claude Code nor Claude Desktop found — see mcp/README.md "
            "to connect one later"
        )
    if wiring.deps == "skipped":
        return "  Claude:    skipped (re-run embeddington-setup to wire it up later)"
    if wiring.deps == "failed":
        return "  Claude:    dependency install failed — see EMB-51 above"
    if wiring.verify in ("missing-tools", "handshake-timeout"):  # it did start
        return f"  Claude:    server check failed ({wiring.verify}) — see EMB-52 above"
    if wiring.verify != "verified":
        return f"  Claude:    server didn't start ({wiring.verify}) — see EMB-52 above"
    if wiring.registration in ("registered", "refreshed", "current"):
        line = (
            "  Claude:    verified — available in every directory\n"
            f"             {claude_step.WHERE_TO_LOOK}"
        )
    elif wiring.registration == "no-cli":
        line = "  Claude:    server verified (Claude Code not found)"
        if wiring.windows is not None:
            line = "  Claude:    server verified (no Claude Code inside WSL2)"
    else:
        line = "  Claude:    verified — run `claude` from this clone to query the graph"
    if wiring.desktop is None:
        return line
    return f"{line}\n  Desktop:   {_desktop_detail(wiring.desktop)}"


_COMMAND_NOT_READY = "[yellow]![/yellow] embeddington command not set up — see the receipt"
_COMMAND_NOT_ON_PATH = (
    "[green]✓[/green] embeddington command installed in ~/.local/bin "
    "(not on your PATH yet; see the receipt)"
)
_COMMAND_READY = "[green]✓[/green] embeddington command ready — try embeddington status"


def _command_step(console, deps, args, input_fn, steps=None):
    """Put the ``embeddington`` command in place and say how it went.

    The shim is idempotent and silent; the PATH question is only asked when the shim is
    usable, and never in an unattended run (the choice is left for a person).

    The shim points at the clone's ``.venv/bin/embeddington``, which exists only once the
    package is installed in ``.venv``. An update re-syncs ``.venv`` only when packaging
    changed in the pull, so a clone pulled by hand can be missing it: re-sync once here,
    and claim the command only when its target is really there.

    Args:
        console: rich Console.
        deps: the step-function bundle (needs "write_shim", "offer_path_entry",
            "command_target_present" and "resync_venv").
        args: parsed CLI args (needs .yes).
        input_fn: prompt reader.
        steps: the `_Steps` tracker, told when the PATH entry was proposed, or None.

    Returns:
        A ready-to-print receipt line.
    """
    shim = deps["write_shim"]()
    if shim == "foreign":
        console.print(_COMMAND_NOT_READY)
        return "  Command:   a different file is at ~/.local/bin/embeddington — left alone"
    if shim == "failed":
        console.print(_COMMAND_NOT_READY)
        return "  Command:   couldn't write ~/.local/bin/embeddington"
    if not deps["command_target_present"]():
        deps["resync_venv"](console)
        if not deps["command_target_present"]():
            console.print(_COMMAND_NOT_READY)
            return (
                "  Command:   not installed yet — re-run the one-line installer to add the "
                "embeddington command"
            )
    outcome = deps["offer_path_entry"](console, args.yes, input_fn)
    if outcome == "declined":
        declined.said_no(_state_dir(), "path-entry", {})
    elif outcome == "added":
        declined.said_yes(_state_dir(), "path-entry", {})
    if outcome == "pending-unattended":
        try:
            queued = deps["propose"]("path-entry", {}, "Put the embeddington command on your PATH.")
            if steps is not None:
                steps.proposed("path-entry", queued)
        except errors.SetupError as exc:
            # Cron runs with SHELL=/bin/sh, and fish has no profile we edit: there is
            # nothing to propose, so the one-line manual note below stands.
            if exc.code != "EMB-72":
                raise
    if outcome in ("on-path", "pending-unattended"):
        # Nothing was asked or printed; the heading above must not stand over nothing.
        console.print(_COMMAND_READY if outcome == "on-path" else _COMMAND_NOT_ON_PATH)
    if outcome == "on-path":
        return "  Command:   embeddington status | update | start | check"
    if outcome == "added":
        return (
            "  Command:   embeddington status | update | start | check (open a new terminal first)"
        )
    return (
        "  Command:   installed at ~/.local/bin/embeddington; add ~/.local/bin to your PATH "
        "to use it anywhere"
    )


def _choose_releases(console, index, *, assume_yes, input_fn):
    """Show every offered release with its sizes, then ask which to install.

    ``a`` (the default, and what an unattended run takes) is every release; ``p`` lists
    them numbered, all ticked: a number toggles one, Enter accepts. The last ticked release
    can't be unticked.

    Args:
        console: rich Console.
        index: The release index (``consumer.releases.index.ReleaseIndex``).
        assume_yes: Take every release without asking (``--yes``).
        input_fn: callable() -> str reading one answer.

    Returns:
        The chosen release names, in index order.
    """
    from installer.engine import display

    entries = list(index.releases)
    names = [e.name for e in entries]
    for line in release_choice.rows(entries):
        display.say(console, line)
    count = release_choice.count_word(len(entries))
    if assume_yes or len(entries) == 1:
        display.say(console, f"Adding all {count}." if len(entries) > 1 else "Adding it.")
        return names
    choice = ui.choose(
        console,
        "Which releases?",
        [("a", release_choice.all_label(entries)), ("p", "Pick")],
        default_key="a",
        input_fn=input_fn,
    )
    if choice == "a":
        return names
    ticked = [True] * len(entries)
    width = max(len(e.label) for e in entries)
    while True:
        for n, entry in enumerate(entries, 1):
            mark = "x" if ticked[n - 1] else " "
            display.say(
                console,
                f"  {n}  [{mark}] {entry.label:<{width}}  ({release_choice.entry_words(entry)})",
            )
        display.say(console, "Type a number to tick or untick it, or press Enter to go on.")
        console.print("> ", end="")
        answer = input_fn().strip()
        if not answer:
            return [name for name, keep in zip(names, ticked, strict=True) if keep]
        if not (answer.isdigit() and 1 <= int(answer) <= len(entries)):
            display.say(console, f"Type a number from 1 to {len(entries)}, or press Enter.")
            continue
        at = int(answer) - 1
        if ticked[at] and sum(ticked) == 1:
            display.say(console, "At least one release must stay ticked.")
            continue
        ticked[at] = not ticked[at]


_OUTCOME_WORDS = {
    "up-to-date": "already current",
    "added": "added",
    "refilled": "its data was gone or incomplete, so it was downloaded again",
    "needs-readd": "incomplete, so it needs adding again",
    "not-offered": "no longer offered",
}
_MODE_WORDS = {"follow-current": "follows the current release", "pinned": "pinned"}
RETIRING = (
    "This install follows the single-release feed, which {verb} updating on {date}. "
    "Run `embeddington releases migrate` to move to per-release feeds."
)


def _release_line(row):
    """``"brazil: applied 2 update(s) (follows the current release)"``, one release's line."""
    outcome = row["outcome"]
    if outcome == "updated":
        words = f"applied {row['applied']} update(s)"
    elif outcome == "failed":
        words = "failed"
        if row.get("repeats", 1) > 1:
            words += f", the same way {row['repeats']} runs in a row"
    else:
        words = _OUTCOME_WORDS.get(outcome, outcome)
    mode = _MODE_WORDS.get(row.get("mode"))
    return f"{row['release']}: {words}" + (f" ({mode})" if mode else "")


def _release_lines(doc, label):
    """The receipt's release lines: one per release, then the run's notes and clean-ups.

    Args:
        doc: ``result["releases"]`` from ``import_step.run_import``.
        label: The first line's left column (``"  Releases: "``); later lines line up.

    Returns:
        The lines, without a trailing newline, markup-escaped (notes quote what a store or
        the feed said, brackets included).
    """
    pad = " " * len(label)
    lines = [
        (label if n == 0 else pad) + _release_line(row) for n, row in enumerate(doc["outcomes"])
    ]
    lines += [f"{pad}Note: {warning}" for warning in doc.get("warnings", [])]
    lines += [f"{pad}{line}" for line in doc.get("pruned", [])]
    return [escape(line) for line in lines]


def _after_releases(console, deps, result, *, flow, steps=None):
    """Queue a release run's proposals; journal its failed releases' cards and return them.

    A proposal that can't be queued is said, and the run still finishes: the update did
    what it could, and the proposal comes back on the next one. Each failed release's card
    goes in the errors journal once, here (R81), so ``embeddington errors`` and
    ``update --json`` name it; the plan path reports the same card without journaling it.

    Args:
        console: rich Console.
        deps: the step-function bundle (``propose``).
        result: ``run_import``'s result.
        flow: The flow the journal records ("install", "repair", "update").
        steps: The `_Steps` tracker, told when a proposal was queued, or None.

    Returns:
        The failed releases' cards, to show after the receipt.
    """
    from installer.engine import cards as journal

    doc = result.get("releases")
    if not doc:
        return []
    for proposal in doc.get("proposals", []):
        kind, name = proposal["kind"], proposal["release"]
        try:
            queued = deps["propose"](kind, {"release": name}, proposal["why"])
            if steps is not None:
                steps.proposed(kind, queued)
        except errors.SetupError as exc:
            console.print(
                f"[yellow]Couldn't queue {escape(kind)} of {escape(name)}: "
                f"{escape(exc.friendly)}[/yellow]"
            )
    failed = [row["card"] for row in doc["outcomes"] if row.get("card") is not None]
    for card in failed:
        journal.record(_state_dir(), card, flow=flow)
    if failed:
        _run_notes.setdefault("release_code", getattr(failed[0], "code", None))
    return failed


def _retiring_line(result):
    """The single-release feed's retirement line, or None (a release install never has one)."""
    when = result.get("retires_on")
    if result.get("mode") == "releases" or not when:
        return None
    verb = "stopped" if _feed_ended(when) else "stops"
    return "  " + RETIRING.format(verb=verb, date=when)


def _feed_ended(day, today=None):
    """Whether the single-release feed's last day ``day`` (ISO) has come (#18).

    The receipt and the doctor's ``feed`` row go by it, and the app's notice counts the same
    way: from the date where the person is, and the day itself counts as passed. A date that
    can't be read hasn't.
    """
    today = today or datetime.now(timezone.utc).astimezone().date()
    try:
        return date.fromisoformat(day) <= today
    except (TypeError, ValueError):
        return False


def _nightly_at(deps, outcome, windows):
    """When the schedule of this outcome runs, or None where the receipt's 06:00 is right.

    A task that was turned off in Windows is turned on again at its own time.
    """
    asks = outcome in ("refreshed", "unchanged") or (windows and outcome == "installed")
    return deps["cron_time"]() if asks else None


def _update_receipt(
    did,
    points,
    entities,
    mcp_changed,
    cron_outcome,
    repo_root,
    wiring=None,
    smoke=None,
    desktop_result=None,
    platform=None,
    scheduler=None,
    windows=False,
    time=None,
    windows_claude_done=None,
):
    """Render a two-shape Update receipt: light when nothing structural changed,
    heavy (enumerated) when one-time upgrades landed.

    Args:
        did: dict of what happened — keys "data_mode", "applied", "deps", "env", and
            "releases" (``result["releases"]`` of a release update) and "retiring" (the
            single-release feed's retirement line) when there are any.
        points, entities: proof-of-life counts.
        mcp_changed: True if mcp/ changed in this pull (drives the restart hint).
        cron_outcome: offer_nightly's or `schedule.refresh`'s return, or None if not
            offered.
        repo_root: the clone root (unused today; kept for symmetry with _cron_receipt).
        wiring: the WiringResult from the Claude step, or None.
        smoke: (status, detail) from smoke_test_server, or None when it did not run.
        desktop_result: the desktop.DesktopResult of this run's Claude Desktop offer, or
            None when none was made.
        platform: "darwin", "linux" or "wsl2" (default: this machine's).
        scheduler: what runs the nightly update, as `schedule.scheduler` names it, for a
            "refreshed" outcome.
        windows: as `_cron_receipt` takes it.
        time: as `_cron_receipt` takes it.
        windows_claude_done: the windows_claude.Refreshed of this run, or None when nobody
            looked. Only a repair that worked is told here.

    Returns:
        A ready-to-print receipt string.
    """
    mode, applied = did.get("data_mode"), did.get("applied", 0)
    if mode == "releases":
        data = f"  Data:     {points:,} vectors · {entities:,} entities"
    elif mode == "diffs" and applied:
        data = (
            f"  Data:     applied {applied} update(s) — {points:,} vectors · {entities:,} entities"
        )
    elif mode == "baseline":
        data = f"  Data:     restored baseline — {points:,} vectors · {entities:,} entities"
    else:
        data = f"  Data:     already current — {points:,} vectors · {entities:,} entities"

    heavy = []
    if did.get("deps"):
        heavy.append("  Deps:     re-synced (dependencies changed in this update)")
    if did.get("mcp_deps"):
        heavy.append("  Deps:     Claude server dependencies updated — reopen Claude Desktop")
    if did.get("env"):
        heavy.append("  Config:   added new settings to consumer/.env")
    if mcp_changed:
        heavy.append(
            "  Code:     Claude search tools updated — your data works now; reopen "
            "Claude Desktop (Claude Code auto-loads) to use the new code"
        )
    if cron_outcome in ("installed", "installed-cron-down"):
        heavy.append(f"  Auto-updates: enabled (daily {time or schedule.cron.DEFAULT_TIME})")
    if cron_outcome == "installed-next-login":
        heavy.append(f"  Auto-updates: enabled (daily 06:00). {schedule.NEXT_LOGIN}")
    if cron_outcome == "refreshed":
        heavy.append(
            "  Auto-updates: the nightly schedule was renewed"
            if scheduler in ("launchd", "task-scheduler")
            else "  Auto-updates: cron refreshed to the current self-upgrading form"
        )
    if wiring is not None and wiring.registration == "refreshed":
        heavy.append("  Claude:   registration repointed at this clone")
    if windows_claude_done is not None and windows_claude_done.code == "refreshed":
        heavy.append("  Windows:  Claude Code's entry was out of date. I repaired it.")

    lines = [data]
    if did.get("releases"):
        lines += _release_lines(did["releases"], "  Releases: ")
    if did.get("retiring"):
        lines.append(did["retiring"])
    # Where there is only cron, the receipt says what it always did.
    own = windows or (platform or _this_machine()["platform"]) == "darwin"
    went_wrong = cron_outcome == "failed" and own
    if heavy:
        lines.append("  One-time upgrades applied:")
        lines.extend(heavy)
    elif not went_wrong:
        lines.append("  Stack, index, and settings already current.")
    if went_wrong:
        lines.append("  Auto-updates: something went wrong, see the error above")
    if smoke is not None:
        status, _detail = smoke
        if status == "ok":
            lines.append("  Claude tools: server answered and lists every tool")
        else:
            lines.append(f"  Claude tools: server check failed ({status}) — see EMB-52 below")
    elif wiring is not None and wiring.deps == "failed":
        lines.append("  Claude tools: the server couldn't be set up — see EMB-51 below")
    if desktop_result is not None:
        lines.append(f"  Desktop:  {_desktop_detail(desktop_result)}")
    return "\n".join(lines)


def _refresh_on_windows(console, deps, wiring):
    """Look after Claude on Windows, once the server it starts has passed its check.

    What a person has to do after a repair that didn't work is printed at once: the old entry can
    be gone then, and a later step may stop the run. After that the caller has to call
    `_told_of_windows`, unless a program still waits for the lines.

    Args:
        console: rich Console, or a `_Kept` that keeps the lines for the receipt.
        deps: the step-function bundle (needs "refresh_windows_claude").
        wiring: what "ensure_claude_wiring" returned.

    Returns:
        A windows_claude.Refreshed, or None when nobody looked.
    """

    def say(done):
        for line in windows_claude.repair_lines(done):
            console.print(f"  {line}", markup=False, highlight=False, soft_wrap=True)

    # "stack": the server starts, and only the databases behind it don't answer now.
    if wiring.verify not in ("verified", "stack"):
        return None
    done = deps["refresh_windows_claude"](say)
    say(done)
    return done


def _told_of_windows(deps):
    """Keep that a person knows of an entry that a repair lost, if they saw this run say it.

    Only for a run that printed `windows_claude.repair_lines`. Those of the nightly update and of
    a background run are only in a log, and Claude Code may not pass them on. So after these the
    status stays red.
    """
    from installer import background

    if _a_person_started_it() and not background.is_the_run(_state_dir(), os.environ):
        deps["windows_claude_told"]()


def _a_person_started_it():
    """Whether a person started this run, at a terminal or in the app, the background too."""
    from installer.engine import levels

    return levels.actor(os.environ, interactive=levels.is_interactive()) == "you"


def _may_refill(args):
    """Whether this run may download a release again whose data is gone from the stores.

    A repair may, whoever starts it: bringing things back is what it is for. Any other run may
    only when a person started it, at a terminal or in the app. The nightly update is neither,
    and nor is a run inside Claude Code, where the re-add waits for a person's yes.

    Args:
        args: parsed CLI args.

    Returns:
        Whether it may.
    """
    return getattr(args, "repair", False) or _a_person_started_it()


def _prove(console, deps, result):
    """The proof of life after an import, which leaves out what the import already reported.

    Args:
        console: rich Console.
        deps: the step-function bundle.
        result: ``run_import``'s result.

    Returns:
        (points, entities, the releases whose data the import said is gone or incomplete).
    """
    rows = (result.get("releases") or {}).get("outcomes", [])
    gone = tuple(row["release"] for row in rows if row.get("emptied") or row.get("incomplete"))
    told = {"reported": gone} if gone else {}
    return *deps["proof_of_life"](console, **told), gone


def _only_not_ready(result):
    """Whether releases failed, and each only because a store couldn't answer yet.

    With any other failure among them there is no second try: it would do that one again too,
    and that can be a download of gigabytes onto a full disk.
    """
    rows = (result.get("releases") or {}).get("outcomes", [])
    failed = [row for row in rows if row["outcome"] == "failed"]
    return bool(failed) and all(row.get("not_ready") for row in failed)


def _settle(console, sleep):
    """Say that the stores aren't ready yet, and give them a moment."""
    console.print(
        "[yellow]Stores still settling (database recovery?) — retrying in a moment...[/yellow]"
    )
    sleep(5)


def _import_with_readiness_retry(console, deps, args, password, *, sleep=None, on_stop=None):
    """Run the import + proof-of-life; retry ONCE if the stores are momentarily not ready.

    A `docker compose up -d --build` that recreates arango (e.g. to apply the memory cap)
    leaves arangod replaying its WAL for a few seconds; the first read fails as EMB-44
    (proof-of-life) and the first diff-apply write fails as EMB-45 (run_import maps any
    unexpected store error to EMB-45 — see import_step Step 8). Both are transient here, so
    wait briefly and retry once before surfacing the error. On an install that holds releases
    each one fails on its own, so rows that say a store wasn't ready count like that error
    (see `_only_not_ready`); nothing was downloaded for them yet. A genuinely broken store
    re-raises the same code on the second try. Auth-free; reuses the verified EMB-44/EMB-45
    signals (no availability probe — see the Task 3 WAL-readiness note for why that was
    rejected).

    Args:
        console: rich Console.
        deps: the step-function bundle (needs "run_import" and "proof_of_life").
        args: parsed CLI args (needs .repo and .force_baseline).
        password: the ArangoDB root password.
        sleep: time.sleep override (injected for testing).
        on_stop: called with the import's result when the import finished but the
            proof-of-life after it stops the run, so that result's release cards are
            still reported (R83). An attempt that is retried is not reported.

    Returns:
        (result, points, entities) on success.

    Raises:
        errors.SetupError: any non-readiness error, or a second consecutive failure.
    """
    sleep = time.sleep if sleep is None else sleep
    again = {}
    for attempt in range(2):
        result = None
        try:
            result = deps["run_import"](
                console,
                _repo_root(),
                password,
                repo=args.repo,
                force_baseline=args.force_baseline,
                refill=_may_refill(args),
                **again,
            )
            again = {"second_try": True}  # each release's outcome is on record now
            if attempt == 0 and _only_not_ready(result):
                _settle(console, sleep)
                continue
            points, entities, _gone = _prove(console, deps, result)
            return result, points, entities
        except errors.SetupError as exc:
            if exc.code in ("EMB-44", "EMB-45") and attempt == 0:
                _settle(console, sleep)
                continue
            if result is not None and on_stop is not None:
                on_stop(result)
            raise


# What the run in progress tells the history recorder (`_recorded` resets it).
_run_notes = {}


def _recorded(flow, deps, on_step, run):
    """`_run_recorded`, with the install held for the whole run (`installer.background`).

    A run that is refused because another one is going never began, so the history has none.
    """
    from installer import background

    with background.in_front(_state_dir(), os.environ, flow):
        return _run_recorded(flow, deps, on_step, run)


def _run_recorded(flow, deps, on_step, run):
    """Run ``run(deps, on_step)`` and add one entry to the run history, however it ends.

    The proof of life and ``on_step`` are wrapped so the entry carries the counts when the
    proof ran, and ``waiting`` when any step ended by proposing a change. A run that doesn't
    get to its end may have announced a change and not proposed it, so there it is only what
    is in Pending. A SetupError (or
    any other error) is recorded with ``ok`` false and re-raised, and so is a run that is
    stopped (`installer.stopping`), as ``stopped``. A run that returns
    non-zero without raising (a failed release) records the first failed release's code,
    else EMB-48, so only a ``waiting`` run reads as paused for a person. Nothing in the
    recording can raise into the flow.

    Args:
        flow: ``install`` or ``update``.
        deps: the step-function bundle.
        on_step: the caller's step callback, or None.
        run: callable(deps, on_step) -> exit code, the flow itself.

    Returns:
        What ``run`` returns.
    """
    from installer.engine import cards, history, levels

    seen, warned = {"waiting": set()}, []
    _run_notes.clear()

    def watch(step, state, detail=None):
        if state == "waiting":
            seen["waiting"].add(detail)
        if on_step is not None:
            on_step(step, state, detail)

    if "proof_of_life" in deps:
        real = deps["proof_of_life"]

        def proof(console, **how):
            seen["counts"] = real(console, **how)
            return seen["counts"]

        deps = {**deps, "proof_of_life": proof}
    started = datetime.now(timezone.utc)

    def note(ok, code, stopped=False, ended=False):
        try:
            waiting = seen["waiting"]
            if waiting and not ended and "kinds_waiting" in deps:
                waiting = waiting & deps["kinds_waiting"]()
            counts = seen.get("counts") or (None, None)
            history.record(
                _state_dir(),
                flow=flow,
                ok=ok,
                code=code,
                started=started,
                finished=datetime.now(timezone.utc),
                actor=levels.actor(os.environ, interactive=levels.is_interactive()),
                points=counts[0],
                entities=counts[1],
                waiting=bool(waiting),
                stopped=stopped,
                warnings=[card["code"] for card in warned],
            )
        except Exception as exc:  # noqa: BLE001 - history must never break a run
            print(f"couldn't record run history ({type(exc).__name__})", file=sys.stderr)

    try:
        with cards.warned() as told:
            warned = told
            rc = run(deps, watch)
    except errors.SetupError as exc:
        note(False, exc.code)
        raise
    except KeyboardInterrupt:
        note(False, None, stopped=True)
        raise
    except Exception:
        note(False, "EMB-99")
        raise
    code = None if rc == 0 else _run_notes.get("release_code") or "EMB-48"
    note(rc == 0, code, ended=True)
    return rc


def _update_flow(console, deps, args, input_fn, on_step=None, on_receipt=None):
    """Fast, idempotent Update: apply every cheap delta (data, container config, .env,
    conditional venv), then a two-shape receipt. Each step no-ops when already current.

    A failed venv re-sync (non-zero `resync_venv` rc) is non-fatal: it prints a warning
    and leaves `did["deps"]` False so the receipt doesn't claim a re-sync that didn't
    happen, but the rest of the update (which is more valuable) still runs. A `merge_env`
    write failure (e.g. `OSError` from a read-only fs or full disk) is mapped to
    `SetupError` EMB-33 so it renders through the normal error path instead of a raw
    traceback.

    Args:
        console: rich Console.
        deps: the step-function bundle (see `_production_deps`).
        args: parsed CLI args.
        input_fn: callable() -> str used for interactive prompts.
        on_step: told as each step starts and ends (see `main`).
        on_receipt: given the receipt's lines once it is printed (see `main`).

    Returns:
        0 on success. 1, the code `main` returns for a failed update, when any release's
        outcome is ``failed``: every other step still runs (the receipt and its cards,
        Claude wiring, the smoke check), so a nightly job's log and any wrapper see the
        failure without the update stopping early. Otherwise this flow only raises via the
        steps it calls, or via the `merge_env` OSError wrap below; a SetupError propagates
        to `main`'s handler, after the release cards gathered so far (R83).
    """
    return _recorded(
        "update",
        deps,
        on_step,
        lambda deps, on_step: _with_release_cards(
            console,
            "update",
            lambda cards: _update_steps(console, deps, args, input_fn, cards, on_step, on_receipt),
        ),
    )


def _update_steps(console, deps, args, input_fn, cards, on_step=None, on_receipt=None):
    """`_update_flow`'s steps; each failed release's card goes in ``cards`` once known.

    ``on_step`` hears the `progress.UPDATE_STEPS` frames, in order; ``on_receipt`` gets the
    receipt's lines.
    """
    steps = _Steps(on_step, deps.get("waits_later"))
    try:
        code = _update_body(console, deps, args, input_fn, cards, steps, on_receipt)
    except (Exception, KeyboardInterrupt) as exc:
        steps.fail(exc)
        # The note's place is the receipt, and there is none. A run that somebody stopped gives
        # a program no document at all, so there the next run says it.
        if steps.new_key and isinstance(exc, Exception):
            _tell_of_the_key(console, deps, on_receipt)
        # These are on the screen already. A stopped run leaves them to the next one as well.
        if steps.on_windows and isinstance(exc, Exception):
            if on_receipt is not None:
                on_receipt(steps.on_windows)
            _told_of_windows(deps)
        raise
    steps.finish()
    return code


def _update_body(console, deps, args, input_fn, cards, steps, on_receipt=None):
    """The update steps proper: each frame to ``steps``, the receipt to ``on_receipt``."""
    from installer.engine import cards as journal
    from installer.engine.pull import Refused

    steps.begin("code")
    _load_the_program()
    deps["own_containers"]()  # before new code comes: a copy that can't update stays as it is
    pre, earlier = _commit_before(deps), deps["left_behind"]()
    pull, said = deps["git_pull"](console), False
    # What a program gets as the receipt. What went wrong on the way is kept too, here and
    # below: without it, the receipt of a stuck clone reads as a quiet update.
    kept = _Kept(console)
    stopped = pull.rc != 0
    if stopped:
        pull, said = _finished_halfway(pull, kept, console, deps)
    pulled = pull.rc == 0
    if pulled:
        pulled = _settled_halfway(pre, earlier, stopped, kept, console, deps)
        _take_back_offer(deps)
    elif not said and not _said_what_stopped(kept, console, deps, steps):
        if isinstance(pull, Refused):
            line = f"git pull failed: {pull.err} Your data is still updated."
            kept.print(line, style="yellow", markup=False, emoji=False, soft_wrap=True)
        else:
            kept.print("[yellow]git pull failed (local changes?) — updating what I can.[/yellow]")
    # [] when the pull failed or moved nothing. What an earlier update left counts as well: it may
    # have moved the commit already, and then stopped.
    changed = [*deps["git_changed_files"](pre), *(earlier if pulled else ())]

    did = {}
    # Venv re-sync ONLY when packaging changed — avoids a multi-second re-resolve (and
    # silently pulling breaking dep majors) on unrelated data updates.
    #
    # mcp/requirements.txt is deliberately NOT part of this test. It used to match
    # `endswith("requirements.txt")`, which fired the root re-sync — `pip install -e
    # ".[setup]"`, which cannot install the MCP server's dependencies — and then reported
    # "Deps: re-synced" in the receipt. The trigger was right, the action was for a
    # different package, and the receipt claimed a success nobody had.
    if any(
        f == "pyproject.toml"
        or (f.endswith("requirements.txt") and not f.startswith("mcp/"))
        or f.startswith("requirements")
        for f in changed
    ):
        resync_result = deps["resync_venv"](console)
        if resync_result.rc != 0:
            kept.print(
                "[yellow]Dependency re-sync failed — data update continues; re-run the "
                "installer if the wizard misbehaves.[/yellow]"
            )
            did["deps"] = False
        else:
            did["deps"] = True

    # The MCP server's own dependencies live in their own file and install into the same
    # venv by a different command. Only for a user who has them: installing dependencies
    # for a component someone declined is not an upgrade, it is a surprise. A fastmcp the
    # server wasn't tested with is what an earlier update leaves when its pip failed.
    if deps["mcp_deps_installed"]() and (
        "mcp/requirements.txt" in changed or deps["fastmcp_version"]()[2] is False
    ):
        did["mcp_deps"] = deps["resync_mcp_deps"](console) != "failed"
        if not did["mcp_deps"]:
            kept.print(
                "[yellow]Couldn't update the Claude server's dependencies — the graph is "
                "unaffected; re-run and choose Repair to retry.[/yellow]"
            )

    try:
        did["env"] = bool(deps["merge_env"](console))
    except UnicodeDecodeError as exc:
        raise stack.unreadable_env_error(_repo_root() / "consumer" / ".env", exc) from exc
    except OSError as exc:
        raise errors.SetupError(
            "EMB-33",
            f"Couldn't update consumer/.env with the memory cap: {exc}",
            "Check permissions/space on consumer/.env and re-run.",
        )

    steps.begin("stack")
    ui.rule(console, "Local stack")
    # up -d --build: cache-cheap no-op when unchanged, and the only thing that lands embed code
    # changes
    steps.new_key = bool(deps["compose_up"](console))
    _wait_for_services(console, deps, args, input_fn)

    steps.begin("graph")
    ui.rule(console, "Knowledge graph")
    # ETA banner ONLY when a real materialize will run (chunk_text absent = never built
    # here yet). A no-op run stays quiet; honors "lead with an ETA only when work happens".
    if deps["index_absent"]():
        console.print(
            "[cyan]First run will build the keyword search index (~3–4 min on a full "
            "graph, one time only — safe to leave running).[/cyan]"
        )
    password = deps["read_password"](console)
    result, points, entities = _import_with_readiness_retry(
        console,
        deps,
        args,
        password,
        on_stop=lambda last: cards.extend(
            _after_releases(console, deps, last, flow="update", steps=steps)
        ),
    )
    did["data_mode"], did["applied"] = result.get("mode"), result.get("applied", 0)
    did["releases"], did["retiring"] = result.get("releases"), _retiring_line(result)
    cards.extend(_after_releases(console, deps, result, flow="update", steps=steps))
    deps["record_update"](did["data_mode"], pull_ok=pulled)

    # Prompt-free, and idempotent: this is the line that repairs an install wired by an
    # older installer without the user doing anything.
    steps.begin("claude")
    ui.rule(console, "Claude")

    def warn(error):
        # Told with the receipt, and also when a later step stops the run. No failure: the
        # code and the data are new, and only Claude's side is broken.
        journal.warn(error, flow="update")
        cards.append(error)

    wiring = deps["ensure_claude_wiring"](console)
    if wiring.error is not None:
        warn(wiring.error)
    said_before = len(kept.lines)
    on_windows = _refresh_on_windows(kept, deps, wiring)
    steps.on_windows = kept.lines[said_before:]

    # A real handshake, not just "the process starts": the only thing that proves a client
    # can connect and see every tool. Only when the user has the server at all, and never
    # fatal — the graph is already updated.
    smoke = None
    if deps["mcp_deps_installed"]():
        smoke = deps["smoke_test_server"]()
        error = claude_step.mcp_verification_error(*smoke, repo_root=_repo_root())
        if error is not None:
            warn(error)
    desktop_result = _offer_desktop_on_update(console, deps, args, input_fn, smoke)

    mcp_changed = any(f.startswith("mcp/") for f in changed)
    cron_outcome = None
    steps.begin("updates")
    if deps["cron_present"]():
        cron_outcome = deps["refresh_cron"](console)  # never prompts
        cron_outcome, waiting = _queue_move(console, deps, cron_outcome)
        if waiting:
            steps.mark("waiting", "schedule-move")
    else:
        ui.rule(console, "Auto-updates")
        cron_outcome = deps["install_cron"](console, args.yes, input_fn)
        cron_outcome, waiting = _queue_schedule(console, deps, cron_outcome)
        if waiting:
            steps.mark("waiting", "schedule-install")

    steps.begin("command")
    deps["record_install_path"]()  # keeps the breadcrumb fresh if the clone ever moves

    ui.rule(console, "Command")
    command_line = _command_step(console, deps, args, input_fn, steps)

    steps.begin("receipt")
    ui.rule(console, "Receipt")
    windows = deps["asks_windows"]()
    kept.print(
        _update_receipt(
            did,
            points,
            entities,
            mcp_changed,
            cron_outcome,
            _repo_root(),
            wiring,
            smoke,
            desktop_result,
            scheduler=deps["scheduler"]() if cron_outcome == "refreshed" else None,
            windows=windows,
            time=_nightly_at(deps, cron_outcome, windows),
            windows_claude_done=on_windows,
        )
    )
    for line in windows_claude.refresh_lines(on_windows) if on_windows else ():
        kept.print(f"  {line}", markup=False, highlight=False, soft_wrap=True)
    kept.print(command_line)
    _show_release_cards(console, cards)  # not kept: a program gets the cards themselves
    _waiting_section(kept, deps)
    if steps.new_key:
        _say_key_note(kept)
    ports = deps["network_notice"]()
    if ports:
        kept.print(f"  Network:  {ports}", style="yellow", markup=False, soft_wrap=True)
    if on_receipt is not None:
        on_receipt(kept.lines)
    if steps.new_key:
        deps["key_note_told"]()
        steps.new_key = False
    if steps.on_windows:
        _told_of_windows(deps)
        steps.on_windows = []
    return 1 if _a_release_failed(result) else 0


def _with_release_cards(console, flow, steps):
    """Run ``steps(cards)``; a SetupError that stops it shows the release cards first (R83).

    ``steps`` puts each failed release's card in ``cards`` (already journaled) as soon as
    the import returns, and shows them after its receipt. When a later step stops the run,
    the cards gathered so far are shown here, before `main` shows the stop card. A fresh
    install that added nothing raises its first release's card carrying the others in
    ``other_cards``: those are journaled and shown here too (`main` journals the raised one).

    Args:
        console: rich Console.
        flow: The flow the journal records ("install", "repair", "update").
        steps: Callable taking the cards list; returns the flow's exit code.

    Returns:
        What ``steps`` returned.
    """
    from installer.engine import cards as journal

    cards = []
    try:
        return steps(cards)
    except errors.SetupError as exc:
        for other in getattr(exc, "other_cards", ()):
            journal.record(_state_dir(), other, flow=flow)
            cards.append(other)
        _show_release_cards(console, cards)
        raise


def _show_release_cards(console, cards):
    """Show each gathered release card once: the list is emptied as they are shown."""
    shown = list(cards)
    cards.clear()
    for card in shown:
        ui.show_error(console, card)


def _a_release_failed(result):
    """Whether any release in a release run's result failed (R76), or was left incomplete."""
    outcomes = (result.get("releases") or {}).get("outcomes", [])
    return any(row["outcome"] == "failed" or row.get("card") is not None for row in outcomes)


def _offer_desktop_on_update(console, deps, args, input_fn, smoke):
    """Offer Claude Desktop during an interactive update, once, to whoever has it unwired.

    Before this, an install made before Desktop support (or before Desktop was installed)
    could only reach the offer through Repair. Made only with a person at the terminal,
    only after this run's handshake passed, and only while Desktop is installed but not
    wired. A "no" is remembered so updates stop asking; `embeddington-setup --desktop`
    still makes the offer on request.

    Args:
        console: rich Console.
        deps: the step-function bundle (needs "has_terminal", "desktop_status",
            "desktop_declined", "offer_desktop" and "remember_desktop_decline").
        args: parsed CLI args (needs .yes).
        input_fn: prompt reader.
        smoke: this run's (status, detail) handshake result, or None when it didn't run.

    Returns:
        The desktop.DesktopResult, or None when no offer was made.
    """
    if args.yes or not deps["has_terminal"]():
        return None
    if smoke is None or smoke[0] != "ok":
        return None
    if deps["desktop_status"]() != "not wired" or deps["desktop_declined"]():
        return None
    ui.rule(console, "Claude Desktop")
    result = deps["offer_desktop"](console, input_fn)
    if result.route == "skipped":
        deps["remember_desktop_decline"]()
        console.print(
            f"[dim]Updates won't ask again. To add it later, run: {desktop.OFFER_COMMAND}[/dim]"
        )
    return result


# `finish_move` in install.sh knows it.
MOVED_BUT_WINDOWS = 3


def _moved_flow(console, deps):
    """`embeddington-setup --moved`: point everything at this folder after it was moved.

    The one-line installer runs this when the install's recorded folder is gone and the
    person named the new one. It refreshes only what is already set up, asks nothing and
    downloads nothing. An update does the same among its other steps.

    Args:
        console: rich Console.
        deps: the step-function bundle (needs "ensure_claude_wiring", "cron_present",
            "schedule_unknown", "asks_windows", "refresh_cron", "write_shim",
            "refresh_windows_claude", "windows_claude_told", "desktop_before_move" and
            "record_install_path"). "refresh_cron" renews a Mac's agent and a task in Windows
            too, and shows why when it can't.

    Returns:
        0; 1 when something still points at the old folder that an update can point here; or
        `MOVED_BUT_WINDOWS` when that is only Claude Code on Windows, which a person has to do.
        A Windows that gave no answer doesn't count: nobody knows what is there.
    """
    root = _repo_root()
    ui.rule(console, "New folder")
    console.print(f"embeddington now lives in {root}.", markup=False, soft_wrap=True)
    done = []
    wiring = deps["ensure_claude_wiring"](console)
    if wiring.error is not None:
        ui.show_error(console, wiring.error)
    if wiring.deps != "absent" and wiring.registration != "absent":
        done.append(("Claude Code", wiring.registration in ("refreshed", "current")))
    on_windows = _refresh_on_windows(console, deps, wiring)
    if on_windows and on_windows.code in ("refreshed", "current", "failed", "by-hand"):
        done.append((windows_claude.CODE, on_windows.code in ("refreshed", "current")))
    # A Mac always renews: a crontab that can't be read looks like none to `cron_present`,
    # and without an agent its line may still name the old folder. The same goes for a WSL2
    # where Windows gave no answer.
    mac = sys.platform == "darwin"
    if mac or deps["cron_present"]() or deps["schedule_unknown"]():
        outcome = deps["refresh_cron"](console)
        if outcome != "absent" or not mac:
            done.append(("Nightly updates", outcome != "failed"))
    done.append(("The embeddington command", deps["write_shim"]() in ("written", "current")))
    for what, ok in done:
        if ok:
            console.print(f"  [green]✓[/green] {what} uses the new folder")
        elif what == "Nightly updates" and (mac or deps["asks_windows"]()):
            # The line, or the agent or task, may have been pointed here: the error says which.
            console.print(f"  [red]✗[/red] {what}: something went wrong, see the error above")
        else:
            console.print(f"  [red]✗[/red] {what} couldn't be pointed at the new folder")
    failed = not all(ok for _what, ok in done)
    # In full: a shortcut that couldn't be written still runs the old folder's command.
    # And in one piece, however long the path is: these are for copying.
    scripts = root / ".venv" / "bin"
    command = shlex.quote(str(scripts / "embeddington"))
    for line in windows_claude.refresh_lines(on_windows, moved=command) if on_windows else ():
        console.print(f"  {line}", markup=False, highlight=False, soft_wrap=True)
    # For Claude Code on Windows the lines above are what helps: an update can't do it either.
    an_update_helps = not all(ok for what, ok in done if what != windows_claude.CODE)
    if an_update_helps:
        console.print(f"  To try again, run: {command} update", markup=False, soft_wrap=True)
    if deps["desktop_before_move"]().startswith(("connected", "wired")):
        # Desktop's settings are only ever changed with a person's yes.
        console.print("  Claude Desktop still uses the old folder. To point it here, run:")
        wire = f"{shlex.quote(str(scripts / 'embeddington-setup'))} --desktop"
        console.print(f"    {wire}", markup=False, soft_wrap=True)
    deps["record_install_path"]()
    if on_windows and windows_claude.repair_lines(on_windows):
        _told_of_windows(deps)
    if an_update_helps:
        return 1
    return MOVED_BUT_WINDOWS if failed else 0


def _desktop_flow(console, deps, args, input_fn):
    """`embeddington-setup --desktop`: the Claude Desktop offer and nothing else.

    Args:
        console: rich Console.
        deps: the step-function bundle (needs "has_terminal" and "desktop_only").
        args: parsed CLI args (needs .yes).
        input_fn: prompt reader.

    Returns:
        1 when the server couldn't be got ready for Desktop (the error is shown), else 0.
    """
    ui.rule(console, "Claude Desktop")
    if args.yes or not deps["has_terminal"]():
        # Desktop is only ever wired with someone there to click Install and read the
        # change, so an unattended run says how instead of doing anything.
        console.print(
            "Claude Desktop is set up only with someone at the keyboard. In a terminal, run:"
        )
        console.print(f"  {desktop.OFFER_COMMAND}")
        return 0
    result = deps["desktop_only"](console, input_fn)
    if result.route in ("unsupported", "not-installed"):
        return 0
    console.print(f"  Desktop:   {_desktop_detail(result)}")
    return 1 if result.route == "failed" else 0


# Said instead of "down" when the daemon never answered: claiming the containers are down
# asserts evidence we do not have, and sends the user to debug the wrong layer.
_UNKNOWN_CONTAINERS = "unknown — Docker isn't answering"


def _largest_release_disk(http_get):
    """The largest offered release's disk estimate in bytes, or None if the index can't be read."""
    try:
        offered = release_choice.read_offered(http_get)
    except (OSError, ValueError):
        return None
    return max((entry.disk_estimate_bytes for entry in offered), default=None)


def _cursor_row(st):
    """The doctor's ``cursor`` row: the single-release cursor, or every held release's."""
    if not st.release_install:
        return ("cursor", st.cursor_present, "present" if st.cursor_present else "missing (EMB-43)")
    if st.release_state_damaged:
        return (
            "cursor",
            False,
            "the release state can't be read (EMB-92); run: embeddington releases list",
        )
    if not st.releases_held:
        return ("cursor", False, "no release is held (run: embeddington releases list)")
    if st.releases_without_cursor:
        names = ", ".join(st.releases_without_cursor)
        run = "" if st.release_change else " (run: embeddington update)"
        return ("cursor", False, f"no cursor yet for {names}{run}")
    return ("cursor", True, "every held release has a cursor")


def _stores_row(st):
    """The doctor's ``stores`` row, saying why when a store refused consumer/.env's login.

    A 401 used to read as "empty". Its likeliest cause is a shell-exported
    ARANGO_ROOT_PASSWORD that set the store's password when the store was created (issue
    193); the row names it only when this process exports a different value, and never
    shows either password: the state carries only whether they differ.
    """
    if st.qdrant_unauthorized:
        return ("stores", False, state.REFUSED_KEY)
    if st.release_change == "running":
        return ("stores", False, f"not checked: {release_health.RUNNING}")
    if st.release_change:
        return ("stores", False, release_health.UNFINISHED[st.release_change])
    troubles = st.release_troubles()
    if troubles:
        return ("stores", False, " ".join(f"{line}." for line in release_health.lines(troubles)))
    if st.stores_populated and st.releases_emptied is None:
        return ("stores", False, "populated, but whether each release is there couldn't be checked")
    if not st.arango_unauthorized:
        return ("stores", st.stores_populated, "populated" if st.stores_populated else "empty")
    return ("stores", False, state.refused_store_login_text(st.exported_password_differs))


def _feed_row(st, today=None):
    """The doctor's ``feed`` row for a single-release install whose feed names its end, or None.

    Advisory: the install works until the date, and after it only its updates stop.
    """
    if st.release_install or not st.retires_on:
        return None
    move = "run: embeddington releases migrate to move to per-release feeds"
    if _feed_ended(st.retires_on, today):
        return (
            "feed",
            False,
            f"the single-release feed stopped updating on {st.retires_on}; {move}",
        )
    return ("feed", True, f"the single-release feed stops updating on {st.retires_on}; {move}")


def _network_row(deps, st):
    """The doctor's ``network`` row: who can connect, as the containers have it. Or None.

    Advisory. It is red only when other computers can connect though the setting says no.
    """
    is_open = deps["network_open"]() if st.docker_reachable else None
    if is_open is None:
        return None
    said = network_access.who_can_connect(is_open)
    if not is_open:
        return ("network", True, said)
    if network_access.still_open(_repo_root() / "consumer" / ".env", is_open=True):
        return ("network", False, f"{said}, though they shouldn't; run: embeddington start")
    return ("network", True, f"{said} (your setting)")


def _store_disk_row(st, largest):
    """The doctor's ``store disk`` row (R51): free space for the stores against a release's size.

    ``ok`` is None (shown as ``?``) when either number is unknown; advisory either way.
    """
    free = st.container_free_bytes
    if free is None:
        return (
            "store disk",
            None,
            "not checked: the container runtime doesn't report the free space where it keeps "
            "the stores' data",
        )
    drive = " on the Windows drive," if st.container_free_on_windows else ""
    where = f"{human_size(free)} free{drive} where the container runtime keeps the stores' data"
    if largest is None:
        return ("store disk", None, f"{where}; the release sizes couldn't be read just now")
    need = f"the largest release needs about {human_size(largest)}"
    if free < largest:
        return ("store disk", False, f"only {where}; {need}")
    return ("store disk", True, f"{where}; {need}")


def _staleness_row(record, label=None):
    """Render the doctor's `updates` row from a record. Advisory: a machine that is behind
    is not a machine that is broken, so this never changes the exit code.

    Args:
        record: The last-update record, or None.
        label: The nightly schedule label (for example ``"cron 06:00"``), or None.

    Returns:
        ``(name, ok, detail)``; the detail ends with the schedule when there is one.
    """
    tier, days = update_record.staleness(record)
    version = (record or {}).get("version", "unknown")
    if tier == "unknown":
        name, ok, detail = "updates", True, "no successful run recorded yet"
    elif tier == "fresh":
        name, ok, detail = "updates", True, f"last successful run {days}d ago ({version})"
    else:
        name, ok = "updates", False
        detail = f"last successful run {days}d ago ({version}) — {tier}"
    if label == status.UNKNOWN_SCHEDULE:
        label = "nightly schedule unknown"
    return (name, ok, f"{detail} · {label}" if label else detail)


def _notice_if_stale(console, deps, *, updating=False):
    """Say plainly, at the start of a run, when updates have not been happening.

    ``updating`` is True for a run that goes straight on to pull: it says itself whether that
    worked, so what stopped the last pull isn't repeated.

    Every way the nightly trigger fails is silent — no cron daemon, a macOS folder
    background jobs cannot read, a laptop asleep at 06:00, a WSL2 distro shut down. The
    cause is named from what can actually be checked (is a job even scheduled, by cron or
    launchd?) rather than guessed at.
    """
    record = deps["read_update_record"]()
    stuck = update_record.code_is_stuck(record) and not updating
    count, waiting, why = deps["own_edits"]() if stuck else (0, None, None)
    if count:
        from installer.engine import edits_change

        line = f"{edits_change.keep_out(count)} {edits_change.advice(waiting)}"
        console.print(line, style="yellow", markup=False, emoji=False, soft_wrap=True)
    elif why:
        console.print(why, style="yellow", markup=False, emoji=False, soft_wrap=True)
    elif stuck and (halfway := deps["halfway_line"]()):
        console.print(halfway, style="yellow", markup=False, emoji=False, soft_wrap=True)
    elif stuck:
        update = path_shim.person_command("update")
        console.print(
            "The last update could not pull new code — your data is current but the code is not. "
            f"To try again, run: {update}",
            style="yellow",
            markup=False,
            emoji=False,
            soft_wrap=True,
        )
    tier, days = update_record.staleness(record)
    if tier in ("unknown", "fresh"):
        return
    name = deps["scheduler"]()
    unread = deps["schedule_unknown"]() or ("the nightly schedule" if name == "unknown" else "")
    if unread and name != "cron":
        cause = (
            f"{unread} couldn't be read, so it isn't known whether automatic updates are set up."
        )
    elif deps["cron_present"]():
        # The URL ends the line, so no full stop gets read as part of it.
        cause = (
            "a nightly job is scheduled but hasn't been running — see auto-updates on your "
            f"platform: {errors.docs_url('updates.md', 'auto-updates-on-your-platform')}"
        )
    else:
        cause = "automatic updates aren't set up on this machine."
    # soft_wrap: the terminal wraps the line, so the URL is never cut in two by a newline.
    console.print(
        f"[yellow]This install last updated successfully {days} days ago — {cause}[/yellow]",
        soft_wrap=True,
    )


_NOT_SET_UP = "not set up (optional)"


def _launcher_row(deps, st, root):
    """The `.mcp.json` row when the file names the in-clone launcher.

    Reports which interpreter `mcp/run-server` would pick. Falling back to the legacy
    `.venv` is what an install looks like after its first update under the previous
    release's code: the server still starts, and the next update moves it to `.mcp-venv`.
    A `.mcp-venv` without the server's packages, and nothing to fall back to, is a setup
    that never finished: the server can't start, so it is never "not set up".
    """
    if not (root / mcp_env.LAUNCHER).exists():
        return (".mcp.json", False, f"names {mcp_env.LAUNCHER}, which isn't there")
    if st.mcp_deps:
        return (".mcp.json", True, f"{mcp_env.LAUNCHER} runs {mcp_env.MCP_ENV_DIR}/bin/python")
    if deps["legacy_mcp_deps"]():
        return (
            ".mcp.json",
            False,
            f"{mcp_env.LAUNCHER} falls back to the legacy .venv — run `embeddington update`",
        )
    if mcp_env.has_python(root, mcp_env.MCP_ENV_DIR):
        return (
            ".mcp.json",
            False,
            f"{mcp_env.MCP_ENV_DIR} is there, but the server's packages aren't installed in it "
            "— run embeddington-setup --repair",
        )
    if mcp_env.has_python(root, mcp_env.LEGACY_ENV_DIR):
        # .venv without the server's deps is the installer's own env: nobody set MCP up.
        return (".mcp.json", True, _NOT_SET_UP)
    return (
        ".mcp.json",
        False,
        f"{mcp_env.LAUNCHER} finds no Python environment — run embeddington-setup",
    )


def _project_config_row(deps, st, root):
    """The advisory `.mcp.json` row: does the in-clone config's server start?

    Args:
        deps: the step-function bundle (needs "legacy_mcp_deps").
        st: the detected InstallState.
        root: the clone root.

    Returns:
        (".mcp.json", ok, detail).
    """
    try:
        servers = json.loads((root / ".mcp.json").read_text()).get("mcpServers", {})
        commands = [spec.get("command", "") for spec in servers.values()]
    except FileNotFoundError:
        return (".mcp.json", True, "none in this clone")
    except (OSError, ValueError, AttributeError):
        return (".mcp.json", False, "can't be read as JSON")
    if mcp_env.LAUNCHER in commands:
        return _launcher_row(deps, st, root)
    if not st.mcp_deps:
        return (".mcp.json", True, _NOT_SET_UP)
    # A bare name (`uv`, `python3`) is looked up on PATH, not in the clone.
    gone = [c for c in commands if c and not ((root / c).exists() if "/" in c else shutil.which(c))]
    if gone:
        return (".mcp.json", False, f"names {gone[0]}, which isn't there")
    return (".mcp.json", True, "its interpreter exists")


def _mcp_deps_row(deps, st):
    """The advisory `mcp deps` row: are the server's packages there, and is fastmcp one of
    the versions the server was tested with?

    Args:
        deps: the step-function bundle (needs "fastmcp_version").
        st: the detected InstallState.

    Returns:
        ("mcp deps", ok, detail).
    """
    if not st.mcp_deps:
        return ("mcp deps", False, "not installed (optional)")
    installed, wanted, fits = deps["fastmcp_version"]()
    if fits is False:
        return (
            "mcp deps",
            False,
            f"fastmcp {installed} is installed, but the server needs {wanted} — run "
            "`embeddington update`",
        )
    version = f"fastmcp {installed}" if installed else "fastmcp's version is unknown"
    return ("mcp deps", True, f"importable by the server's own interpreter; {version}")


def _mcp_wiring_rows(deps, st):
    """The three advisory doctor rows about how Claude reaches the server.

    All three are advisory: MCP stays optional, so none of them may change the exit code.

    Args:
        deps: the step-function bundle (needs "registration", "smoke_test_server"
            and "legacy_mcp_deps").
        st: the detected InstallState.

    Returns:
        Rows of (name, ok, detail): mcp python, .mcp.json, mcp tools.
    """
    root = _repo_root()
    config_row = _project_config_row(deps, st, root)
    if not st.mcp_deps:
        return [("mcp python", True, _NOT_SET_UP), config_row, ("mcp tools", True, _NOT_SET_UP)]
    expected = mcp_env.mcp_python(root)

    registered = deps["registration"]()
    if registered is None:
        python_row = (
            "mcp python",
            True,
            f"not registered in Claude Code as {claude_step.USER_SCOPE_NAME} (optional) — to add "
            "it: embeddington-setup --repair",
        )
    elif not Path(registered[0]).exists():
        python_row = ("mcp python", False, f"Claude is wired to {registered[0]}, which is gone")
    elif not mcp_env.is_own_python(registered[0], root):
        python_row = (
            "mcp python",
            False,
            f"Claude is wired to {registered[0]}, not this clone's {expected}",
        )
    else:
        python_row = ("mcp python", True, f"Claude is wired to {expected}")

    status, detail = deps["smoke_test_server"]()
    tools_row = (
        ("mcp tools", True, "server answered and lists every tool")
        if status == "ok"
        else ("mcp tools", False, f"{status}" + (f": {detail}" if detail else ""))
    )
    return [python_row, config_row, tools_row]


def _desktop_rows(deps):
    """The advisory Claude Desktop row; none where Desktop doesn't exist (off macOS).

    "wired, never connected" is the one state worth a red mark: an entry Desktop has but
    never started. Not wired or not installed is a choice, not a fault.

    Args:
        deps: the step-function bundle (needs "desktop_status" and "desktop_server").

    Returns:
        A list of zero or one (name, ok, detail) rows.
    """
    state = deps["desktop_status"]()
    if state == "unsupported":
        return []
    if state == "wired, never connected":
        return [("desktop", False, "wired, never connected — quit and reopen Claude Desktop")]
    if state == "not wired":
        return [("desktop", True, f"not wired (optional) — to add it: {desktop.OFFER_COMMAND}")]
    if state == "not installed":
        return [("desktop", True, f"{state} (optional)")]
    if deps["desktop_server"]() == desktop.UNKNOWN_SERVER:
        state += desktop.UNSURE_WHICH
    return [("desktop", True, state)]


def _windows_rows(deps):
    """The advisory rows on Claude on Windows; none outside WSL2, or for one that isn't there.

    Only an entry of ours that is wrong is red. None, another install's or no answer is no fault.

    Args:
        deps: the step-function bundle (needs "windows_claude_state").

    Returns:
        A list of (name, ok, detail) rows.
    """
    state = deps["windows_claude_state"]()
    rows = []
    for name, part in ((windows_claude.CODE, "code"), (windows_claude.DESKTOP, "desktop")):
        found = windows_claude.described(state, part, status.relative_time) if state else None
        if found is not None:
            ok = {"bad": False, "unsure": None}.get(found.mark, True)
            said = [found.text, *(line.removesuffix(".") for line in found.unseen)]
            # Last, and without a full stop behind it: it ends in a command to copy.
            rows.append((name, ok, ". ".join([*said, *([found.fix] if found.fix else [])])))
    return rows


def _env_row(st):
    """The doctor's `consumer/.env` row: there, missing, or there but unreadable."""
    if not st.env_present:
        return ("consumer/.env", False, "missing (EMB-33)")
    if st.env_unreadable:
        return (
            "consumer/.env",
            False,
            "can't be read: it isn't UTF-8 text, or your user may not open it (EMB-33)",
        )
    return ("consumer/.env", True, "present")


def _doctor_rows(deps):
    """Gather everything --check reports, without printing it.

    Args:
        deps: the step-function bundle.

    Returns:
        (preflight results, rows of (name, ok, detail), healthy). `healthy` is the exit
        decision: preflight plus the core install checks. The MCP rows are advisory and
        never feed it.
    """
    st = deps["detect_state"](None)
    results = deps["run_preflight"](None)
    cursor_row, feed_row = _cursor_row(st), _feed_row(st)
    network_row = _network_row(deps, st)
    rows = [
        _env_row(st),
        (
            "containers",
            st.containers_running,
            "qdrant+arango running"
            if st.containers_running
            else ("down (EMB-31)" if st.docker_reachable else _UNKNOWN_CONTAINERS),
        ),
        (
            "embed",
            st.embed_running,
            "running"
            if st.embed_running
            else ("down (EMB-32)" if st.docker_reachable else _UNKNOWN_CONTAINERS),
        ),
        *([network_row] if network_row else []),
        _stores_row(st),
        cursor_row,
        *([feed_row] if feed_row else []),
        _store_disk_row(st, deps["largest_release_disk"]()),
        _mcp_deps_row(deps, st),
        (
            "mcp config",
            st.mcp_password_resolvable,
            "password resolvable (mcp/.env or consumer/.env)"
            if st.mcp_password_resolvable
            else "no password in mcp/.env or consumer/.env — Claude can't authenticate",
        ),
        _staleness_row(deps["read_update_record"](), label=status.schedule_label(deps)),
        (
            "mcp reach",
            st.mcp_registered,
            f"registered as {claude_step.USER_SCOPE_NAME} (every directory)"
            if st.mcp_registered
            else "this clone only (project scope)",
        ),
        *_mcp_wiring_rows(deps, st),
        *_desktop_rows(deps),
        *_windows_rows(deps),
    ]
    install_ok = (
        st.env_present
        and not st.env_unreadable
        and st.containers_running
        and st.embed_running
        and st.stores_populated
        and st.releases_emptied == ()
        and not st.release_troubles()
        and st.release_change is None
        and cursor_row[1]
    )
    return results, rows, all(r.ok for r in results) and install_ok


def _doctor(console, deps):
    """--check: render state + preflight, mutate nothing, exit 0 iff healthy.

    [CRITIC] embed is part of health: it powers vector_search, and a doctor that exits
    0 with the embed container down blesses an install whose query path is dead. The MCP
    rows stay advisory (the graph is usable without Claude).
    """
    ui.rule(console, "Doctor")
    looking = "Looking at the containers, the databases and Claude's server. It can take a minute."
    if console.is_terminal and not console.is_dumb_terminal:
        with console.status(looking):
            results, rows, healthy = _doctor_rows(deps)
    else:
        console.print(looking)
        results, rows, healthy = _doctor_rows(deps)
    _render_rows(console, results)
    ui.check_rows(console, rows)
    return 0 if healthy else 1


def _doctor_json(deps):
    """--check --json: one JSON document on stdout, nothing else; exit 0 iff healthy.

    Reuses `_doctor_rows`, so it can never disagree with the human doctor.
    """

    def rows_of(items):
        # A row that couldn't be checked (ok None) stays ok false, marked unknown.
        return [
            {"name": n, "ok": bool(ok), "detail": d, **({"unknown": True} if ok is None else {})}
            for n, ok, d in items
        ]

    from installer.engine import jsonout

    try:
        with jsonout.stdout_to_stderr():  # a step that prints must not reach the document
            results, rows, healthy = _doctor_rows(deps)
    except errors.SetupError as err:
        print(
            json.dumps(
                {
                    "schema": 1,
                    "healthy": False,
                    "error": {"code": err.code, "friendly": err.friendly, "fix": err.fix},
                },
                indent=2,
            )
        )
        return 1
    print(
        json.dumps(
            {
                "schema": 1,
                "healthy": healthy,
                "preflight": rows_of((r.name, r.ok, r.detail) for r in results),
                "rows": rows_of(rows),
            },
            indent=2,
        )
    )
    return 0 if healthy else 1


def _not_installed_error(verb):
    return errors.SetupError(
        "EMB-34",
        f"There is no embeddington install here yet, so there is nothing to {verb}.",
        "Run embeddington-setup to install it first.",
    )


def _say_key_note(console):
    console.print(f"  Qdrant:   {stack.KEY_NOTE}", style="yellow", markup=False, soft_wrap=True)


def _tell_of_the_key(console, deps, on_receipt=None):
    """Say outside a receipt that Qdrant has a key now, to a program too, and keep that."""
    kept = _Kept(console)
    _say_key_note(kept)
    if on_receipt is not None:
        on_receipt(kept.lines)
    deps["key_note_told"]()


def _start_containers(console, deps, on_receipt=None):
    """Start the containers, and say so when that gave an older install's Qdrant its key."""
    if deps["compose_up"](console):
        _tell_of_the_key(console, deps, on_receipt)


def _is_set_up(st):
    """Whether an install is there whose stores may only be starting: settings and a cursor.

    A store that refuses this folder's password or key has answered: waiting changes nothing, and
    running containers can be another copy's (`_install_body` leaves those alone).
    """
    refused = st.arango_unauthorized or st.qdrant_unauthorized
    return st.env_present and st.cursor_present and not refused


def _goes_on_as_update(st):
    """Whether an unattended run with this state is an update.

    Only stores that were read and are empty need what an install does.
    """
    return _is_set_up(st) and (st.stores_populated or not st.stores_read)


def _wait_for_slow_stores(console, deps, st, tell):
    """Start what isn't running and wait for the stores, for an unattended run that decides then.

    A computer that just started is still loading them, and an install must not be taken for none:
    the install's way brings no new code. The search model isn't waited for, as it isn't asked.

    Args:
        console: rich Console.
        deps: the step-function bundle (needs "own_containers", "compose_up", "wait_for_stores").
        st: the detected InstallState.
        tell: callable(str), for the screen and the log.

    Returns:
        The InstallState afterwards. Stores that stayed silent, or containers that didn't start,
        are no error here: new code can be what repairs them, and the update says it again.

    Raises:
        SetupError: EMB-94 beside another run; EMB-39 for another copy's containers.
    """
    from installer import background

    failed = None
    tell("The databases don't answer yet, so I wait for them to start.")
    with background.in_front(_state_dir(), os.environ, "update"):
        deps["own_containers"]()
        try:
            if not st.containers_running:
                _start_containers(console, deps)
            deps["wait_for_stores"](console)
        except errors.SetupError as err:
            failed = f"{err.code}: {err.friendly}"
    st = deps["detect_state"](console)
    if failed:  # a store that refuses us by now gets no update
        goes_on = " I go on with the update for its new code." if _goes_on_as_update(st) else ""
        tell(failed + goes_on)
    return st


def _start_flow(console, deps, args, input_fn, on_receipt=None):
    """Bring the stack up: Docker (never installed unattended), compose, readiness.

    Args:
        console: rich Console.
        deps: the step-function bundle.
        args: parsed CLI args.
        input_fn: prompt reader.
        on_receipt: given what a program should know of the start (see `main`).

    Returns:
        0 when the containers and the embed service are running afterwards, else 1.
        Docker, compose and readiness failures raise EMB-2x/EMB-31/EMB-32 from the steps,
        and a consumer/.env with no usable password raises EMB-33 before compose runs.
    """
    ui.rule(console, "Local stack")
    deps["ensure_docker"](console, args.yes, input_fn)
    _start_containers(console, deps, on_receipt)
    _wait_for_services(console, deps, args, input_fn)
    st = deps["detect_state"](console)
    if st.containers_running and st.embed_running:
        console.print("[green]✓[/green] embeddington is up. Check it with: embeddington status")
        return 0
    console.print(
        "[red]✗[/red] The stack didn't come up cleanly. See: embeddington check "
        f"({errors.anchor('EMB-31')})"
    )
    return 1


def _gate_preflight(console, results):
    """Turn fatal CheckResults into SetupErrors; warnings just render."""
    _render_rows(console, results)
    for r in results:
        if r.ok:
            continue
        if r.name == "disk":
            raise errors.SetupError(
                "EMB-15",
                f"Not enough free disk: {r.detail}.",
                r.fix or "Free up some disk space and re-run.",
            )
        if r.name.startswith("port"):
            raise errors.SetupError(
                "EMB-24",
                f"{r.name} is {r.detail}.",
                port_owner.FIX,
            )
        # python/docker not-ok are handled by bash / the ladder respectively.


class _Steps:
    """Reports a flow's steps to ``on_step`` (a no-op when None): one open step at a time.

    ``begin`` closes the open step as done (or as whatever `mark` set) and opens the next;
    `finish` closes the last. A SetupError, or any other error, that stops the flow closes
    the open step as failed, with the EMB code as detail, before it propagates. So does
    somebody stopping it, without a code.

    A run from answers proposes its changes only once it is through. Its ``waits_later`` says,
    for the step that ends as done, the kind of the change that will wait then, or None.
    """

    def __init__(self, on_step, waits_later=None):
        self._waits_later = waits_later or (lambda _step: None)
        self._on_step = on_step or (lambda step, state, detail=None: None)
        self._open = None
        self._end = ("done", None)
        self.new_key = False  # an update's containers have a key the person hasn't heard of
        self.on_windows = []  # what the person has to do about Claude on Windows, for a program

    def begin(self, name):
        """Close the open step and start ``name``."""
        self.finish()
        self._open = name
        self._on_step(name, "start", None)

    def mark(self, state, detail=None):
        """End the open step as ``state`` instead of done (``skipped``, ``waiting``)."""
        self._end = (state, detail)

    def proposed(self, kind, queued):
        """Note a proposal made in the open step: ``queued`` (the id propose returned) is
        None when the change was already in place or refused, which waits for no one.
        The first kind is the detail."""
        if queued and self._end[0] != "waiting":
            self.mark("waiting", kind)

    def finish(self):
        """Close the open step, if any."""
        if self._open is not None:
            state, detail = self._end
            if state == "done" and (kind := self._waits_later(self._open)):
                state, detail = "waiting", kind
            self._on_step(self._open, state, detail)
        self._open, self._end = None, ("done", None)

    def fail(self, exc):
        """Close the open step as failed."""
        if self._open is not None:
            self._on_step(self._open, "failed", getattr(exc, "code", None))
        self._open, self._end = None, ("done", None)


def _install_flow(console, deps, st, args, input_fn, on_step=None, *, repairing=False):
    """Fresh install, resume or repair: every step checks for itself what is left to do.

    ``repairing``: the person asked for a repair, with ``--repair`` or in the menu.

    Returns:
        0 when it finished. 1, as for an update (R76), when it finished but a release
        failed (a fresh install's add, or a repair's update of a release): every step
        still ran, and the receipt and the release's card say what failed. A SetupError
        propagates to `main`'s handler, after the release cards gathered so far (R83).
    """
    flow = "repair" if args.repair else "install"
    return _recorded(
        "install",
        deps,
        on_step,
        lambda deps, on_step: _with_release_cards(
            console,
            flow,
            lambda cards: _install_steps(
                console, deps, st, args, input_fn, cards, on_step, repairing=repairing
            ),
        ),
    )


def _install_steps(console, deps, st, args, input_fn, cards, on_step=None, *, repairing=False):
    """`_install_flow`'s steps; each failed release's card goes in ``cards`` once known.

    ``on_step`` hears the ten `progress.INSTALL_STEPS` frames, in order.
    """
    steps = _Steps(on_step, deps.get("waits_later"))
    try:
        code = _install_body(console, deps, st, args, input_fn, cards, steps, repairing=repairing)
    except (Exception, KeyboardInterrupt) as exc:
        steps.fail(exc)
        raise
    steps.finish()
    return code


def _install_body(console, deps, st, args, input_fn, cards, steps, *, repairing=False):
    """The install steps proper, reporting each frame to ``steps``."""
    from installer.engine.plan import brought_up_to_date

    steps.begin("check")
    deps["own_containers"]()  # before the disk and the ports, which would be the wrong advice
    results = deps["run_preflight"](console)
    _gate_preflight(console, results)
    steps.begin("docker")
    deps["ensure_docker"](console, args.yes, input_fn)
    deps["own_containers"]()  # again: the container runtime may answer only now

    steps.begin("stack")
    ui.rule(console, "Local stack")
    deps["ensure_env"](console)
    password = deps["read_password"](console)
    # Running ones are built and started again too: a build that failed leaves the old ones up.
    # But only once ArangoDB has shown they're this folder's (`InstallState.arango_accepted`).
    if st.arango_accepted or not (st.containers_running and st.embed_running):
        _start_containers(console, deps)
    _wait_for_services(console, deps, args, input_fn)

    steps.begin("graph")
    ui.rule(console, "Knowledge graph")
    result = deps["run_import"](
        console,
        _repo_root(),
        password,
        repo=args.repo,
        force_baseline=args.force_baseline,
        choose_releases=lambda index: _choose_releases(
            console, index, assume_yes=args.yes, input_fn=input_fn
        ),
        refill=_may_refill(args),
    )
    cards.extend(
        _after_releases(
            console, deps, result, flow="repair" if args.repair else "install", steps=steps
        )
    )
    steps.begin("prove")
    points, entities, gone = _prove(console, deps, result)
    if not gone:
        console.print(
            f"[green]✓[/green] {points:,} vectors · {entities:,} entities — she's a real graph, "
            "man."
        )

    steps.begin("record")
    deps["record_update"](result.get("mode"))

    steps.begin("claude")
    ui.rule(console, "Claude")
    wiring = deps["claude_wiring"](console, args.yes, input_fn)

    steps.begin("updates")
    ui.rule(console, "Auto-updates")
    cron_outcome = deps["install_cron"](console, args.yes, input_fn)
    cron_outcome, waiting = _queue_schedule(console, deps, cron_outcome)
    if waiting:
        steps.mark("waiting", "schedule-install")
    elif cron_outcome != "turned-off":  # the receipt says it stays off: no change to it waits
        cron_outcome, waiting = _queue_move(console, deps, cron_outcome)
        if waiting:
            steps.mark("waiting", "schedule-move")

    steps.begin("command")
    # Breadcrumb for the next bootstrap: without it, install.sh has no way to know this
    # clone exists and defaults its prompt to $HOME/embeddington.
    if not deps["record_install_path"]():
        console.print(
            "[dim]note: couldn't record this install's location; the installer may ask "
            "for the path again next time.[/dim]"
        )

    ui.rule(console, "Command")
    command_line = _command_step(console, deps, args, input_fn, steps)

    steps.begin("receipt")
    ui.rule(console, "Receipt")
    if result.get("releases"):
        data = "\n".join(_release_lines(result["releases"], "  Releases:  "))
    else:
        data = f"  Version:   {result['cursor']}"
        # Only a repair says it: an install that goes on after a stop is still the first one,
        # and a first baseline is the data itself, not newer data.
        # A baseline that was asked for is said by any run.
        baseline = result.get("mode") == "baseline"
        forced = baseline and args.force_baseline
        first = baseline and not st.cursor_present
        says = forced or (repairing and not first)
        newer = brought_up_to_date(result, forced=forced) if says else None
        if newer:
            data += f"\n  Data:      {newer}"
    retiring = _retiring_line(result)
    if retiring:
        data += "\n" + retiring
    windows = deps["asks_windows"]()
    nightly_at = _nightly_at(deps, cron_outcome, windows)
    console.print(
        f"  Install:   {_repo_root()}\n"
        f"  State:     {state_paths.resolve_state_dir(os.environ, Path.home())}\n"
        f"{data}\n"
        f"{_claude_receipt(wiring)}\n"
        f"{_cron_receipt(cron_outcome, _repo_root(), time=nightly_at, windows=windows)}\n"
        f"{command_line}\n"
        f"  Health:    embeddington-setup --check\n"
        f"  Leaving?   embeddington-setup --uninstall\n"
    )
    _show_release_cards(console, cards)
    _waiting_section(console, deps)
    return 1 if _a_release_failed(result) else 0


def _menu(console, deps, st, args, input_fn, on_step=None):
    """Existing install: Update / Repair / Uninstall / Quit."""
    choice = ui.choose(
        console,
        "This box already has embeddington. What'll it be?",
        [
            ("u", "Update — get the latest (data, config, small fixes). Start here."),
            (
                "r",
                "Repair — search broken or a container won't start? Re-checks every part, "
                "fixes what is broken and brings your data up to date, as in an update.",
            ),
            ("x", "Uninstall — remove embeddington (interactive, per-item)"),
            ("q", "Quit"),
        ],
        default_key="u",
        assume_yes=args.yes,
        input_fn=input_fn,
    )
    if choice == "q":
        return 0
    if choice == "x":
        return deps["run_uninstall"](console, args.yes, args.really_delete_data, input_fn)
    if choice == "r":
        return _install_flow(console, deps, st, args, input_fn, on_step, repairing=True)
    # Update: the fast idempotent pass (data + container config + .env + conditional venv).
    return _update_flow(console, deps, args, input_fn, on_step)


def _build_parser():
    parser = argparse.ArgumentParser(prog="embeddington-setup")
    parser.add_argument(
        "--yes", action="store_true", help="unattended: defaults everywhere, no prompts"
    )
    parser.add_argument(
        "--check", action="store_true", help="doctor mode: report health, change nothing, exit 0/1"
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="interactively remove embeddington (per-item consent)",
    )
    parser.add_argument(
        "--update", action="store_true", help="run the update flow directly (no menu)"
    )
    parser.add_argument(
        "--repair",
        action="store_true",
        help="run the repair flow directly (no menu): re-check every part, fix what is broken "
        "and bring your data up to date, as in an update",
    )
    parser.add_argument("--start", action="store_true", help="bring the local stack up")
    parser.add_argument(
        "--desktop",
        action="store_true",
        help="add embeddington to Claude Desktop (macOS, or Windows from WSL2), nothing else",
    )
    parser.add_argument(
        "--moved",
        action="store_true",
        help="after moving this folder: point Claude, nightly updates and the command here",
    )
    parser.add_argument(
        "--json", action="store_true", help="with --check: print one JSON document, nothing else"
    )
    parser.add_argument(
        "--really-delete-data",
        action="store_true",
        help="with --yes: allow unattended deletion of data volumes/clone",
    )
    parser.add_argument(
        "--force-baseline",
        action="store_true",
        help="forwarded to the updater: re-restore the full baseline",
    )
    parser.add_argument(
        "--repo",
        default="whiffernet/embeddington",
        help="owner/name of the releases repo (default: %(default)s)",
    )
    return parser


def _flow_name(args):
    """Name the flow a run was in, for the errors journal."""
    for flag, name in (
        ("check", "check"),
        ("uninstall", "uninstall"),
        ("update", "update"),
        ("repair", "repair"),
        ("start", "start"),
        ("desktop", "desktop"),
        ("moved", "moved"),
    ):
        if getattr(args, flag, False):
            return name
    return "install"


def setup(argv=None):
    """``embeddington-setup``: `main`, with a calm end when somebody stops it.

    Args:
        argv: Arguments excluding the program name (default: sys.argv).

    Returns:
        The process exit code.
    """
    return stopping.run(lambda: main(argv))


def main(
    argv=None,
    *,
    console=None,
    deps=None,
    input_fn=input,
    on_error=None,
    on_step=None,
    on_receipt=None,
):
    """Entry point: parse flags, build/accept deps, and dispatch to the right flow.

    Args:
        argv: command-line arguments (excluding the program name), or None to read
            from sys.argv via argparse's default behavior.
        console: a rich Console to render to, or None to build the production one.
        deps: the step-function bundle (see `_production_deps`), or None to build the
            real production wiring. This is the injection seam tests use to swap any
            step for a stub without touching the flow logic.
        input_fn: callable() -> str used for interactive prompts, defaults to `input`.
        on_error: optional callable(SetupError), called with the error that ended the run
            after its card is recorded, so a caller can report this run's error rather
            than whatever the errors journal last held.
        on_step: optional callable(step, state, detail=None), told as each step of an
            install, repair or update starts (``"start"``) and ends (``"done"``,
            ``"skipped"``, ``"failed"`` with the EMB code, or ``"waiting"`` when it ended
            by proposing a change). Names are `installer.engine.progress.INSTALL_STEPS` and
            `UPDATE_STEPS`. Additive: steps print what they always did.
        on_receipt: optional callable(list of str), called by an ``--update`` once its
            receipt is printed, with what the receipt says as plain lines. When the new code
            couldn't be pulled, the line that said so comes first. When the run stops before
            that, or in a start, it is called only to say that Qdrant has a key now. No other
            flow calls it.

    Returns:
        Process exit code. 0 on success; 1 if a `SetupError` was raised anywhere in
        the flow. `--check` (doctor mode) repurposes this as a health probe: 0 means
        healthy, 1 means unhealthy, and neither exit mutates anything.
    """
    args = _build_parser().parse_args(argv)
    console = ui.make_console() if console is None else console
    repo_root = _repo_root()
    # Opened before any step runs, so a failure in the very first one is already on
    # disk. Journaling is skipped entirely when deps are injected: a test supplying its
    # own steps has no runner to wrap, and should not write to the real state dir.
    log = None
    redact = None
    if deps is None:
        log = runlog.open_log(_state_dir())
        # Every line is redacted: URL credentials, and this install's passwords.
        redact = runlog.redactor(lambda: stack._known_passwords(repo_root / "consumer"))
        deps = _production_deps(
            repo_root,
            args,
            runlog.wrap(runner.run, log, redact=redact),
            lambda text: runlog.note(log, text, redact=redact),
            nobody_waits=_is_nightly(repo_root, args),
        )

    if args.check and args.json:
        return _doctor_json(deps)  # before the banner: stdout must be JSON only

    ui.show_banner(console)
    try:
        if args.check:
            return _doctor(console, deps)
        if args.moved:
            return _moved_flow(console, deps)
        # Deliberately here and not in the receipt: by receipt time this run has just
        # updated, so the record is always fresh and the line would never fire. The moment
        # it is worth saying is when someone returns after a long gap.
        # `--yes` alone is the nightly job: the menu takes Update for it.
        other = args.start or args.desktop or args.repair or args.uninstall
        _notice_if_stale(console, deps, updating=args.update or (args.yes and not other))
        st = deps["detect_state"](console)
        if args.uninstall:
            return deps["run_uninstall"](console, args.yes, args.really_delete_data, input_fn)

        # `embeddington update|start`: set up means a clone with its settings and a cursor.
        # The stack itself may be stopped, which is exactly when `start` is wanted.
        verb = (
            "update"
            if args.update
            else "start"
            if args.start
            else "connect to Claude Desktop"
            if args.desktop
            else None
        )
        if verb and not (st.env_present and st.cursor_present):
            raise _not_installed_error(verb)
        if args.start:
            return _start_flow(console, deps, args, input_fn, on_receipt)
        if args.desktop:
            return _desktop_flow(console, deps, args, input_fn)

        # [#87] A daemon that isn't answering makes a complete install look like a bare
        # machine: `docker compose ps` fails, containers read as not-running, and routing
        # sends the user through the fresh-install flow — where Uninstall, which only the
        # menu offers, is unreachable. Give the ladder its chance, then ask again.
        #
        # Deliberately only when Docker is INSTALLED and merely not answering. With no
        # binary at all the ladder may install one, and that has to stay behind preflight's
        # disk and port gates inside the install flow rather than running ahead of them.
        # A ladder failure propagates as its own EMB-2x, exactly as it would have a moment
        # later — the user is blocked on Docker either way.
        if st.docker_present and not st.docker_reachable:
            deps["ensure_docker"](console, args.yes, input_fn)
            st = deps["detect_state"](console)

        if args.update:
            return _update_flow(console, deps, args, input_fn, on_step, on_receipt)
        if args.repair:
            # Repair is the install flow, where every step re-checks itself. Without this
            # flag only the menu reaches it, and an unattended menu takes Update.
            return _install_flow(console, deps, st, args, input_fn, on_step, repairing=True)

        installed = st.containers_running and st.stores_populated and st.cursor_present
        if installed:
            return _menu(console, deps, st, args, input_fn, on_step)
        if args.yes and _is_set_up(st):  # the nightly run, mostly

            def tell(line):
                console.print(line, markup=False, soft_wrap=True)
                runlog.note(log, line, redact=redact)

            if not st.docker_present:  # not on the PATH, which doesn't mean that it is gone
                deps["ensure_docker"](console, args.yes, input_fn)
                st = deps["detect_state"](console)
            if not st.stores_read:
                st = _wait_for_slow_stores(console, deps, st, tell)
            if _goes_on_as_update(st):
                return _update_flow(console, deps, args, input_fn, on_step)
        return _install_flow(console, deps, st, args, input_fn, on_step)
    except errors.SetupError as err:
        runlog.note(log, f"{err.code} {err.friendly}", redact=redact)
        from installer.engine import cards

        cards.record(_state_dir(), err, flow=_flow_name(args))
        if on_error is not None:
            on_error(err)
        ui.show_error(console, err)
        # Only promise a log that exists: open_log degrades to a no-op journal when the
        # state dir is unwritable, and pointing a stuck user at a missing file is worse
        # than saying nothing.
        if log is not None and log.enabled:
            console.print(
                f"[dim]A log of this run is at {runlog.log_path(_state_dir())} — "
                "send it along if you need a hand.[/dim]"
            )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
