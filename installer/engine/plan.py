"""The install plan: what this machine looks like, what to ask, and what would happen.

`build_install_plan` is strictly read-only. It senses the machine (the same probes the
findings use), turns the answers a person still has to give into questions with the
recommended option first and the reason and evidence beside every option, and lists the
actions the default answers would lead to, each with its change level. It never creates the
state directory, never writes settings or a journal, and never runs a command that changes
anything. The plan holds findings and questions only: no ``.env`` value is ever read into it.

`parse_answers` checks a set of answers against a plan, and `apply_install` carries them
out (``embeddington install --answers``): just-do-it work runs at once, and every
preview-first change is proposed to Pending for a person to approve. Nothing here approves
or applies a preview-first change.

Plan mode runs on a machine with only ``rich`` installed (the launcher's first step), so
this module and everything it imports at module level stay light: the wizard and its steps
are imported inside `apply_install`.
"""

import itertools
import json
import re
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from installer import (
    cron,
    declined,
    disk_room,
    docker_case,
    docker_ladder,
    docker_probe,
    path_shim,
    release_choice,
    schedule,
    windows_claude,
    windows_side,
)
from installer.claude_step import linux_claude
from installer.docker_case import runtime_name
from installer.docker_probe import find_runtimes, installed, rank_runtimes
from installer.engine import cards, jsonout, paths, reading, settings
from installer.engine.appliers import RuntimeInstall
from installer.engine.findings import (
    UNFINISHED,
    collect_findings,
    findings_to_json,
    look_at_windows,
)
from installer.engine.levels import Level
from installer.errors import SetupError

SCHEMA = 1
DEFAULT_UPDATE_TIME = "06:00"
DEFAULT_INSTALL_DIR = "~/embeddington"

_COLIMA_REASON = "it's three short manual steps the installer shows you"


@dataclass(frozen=True)
class Option:
    """One answer to a question.

    Attributes:
        value: The stable answer id, such as ``update`` or ``install:orbstack``.
        label: Plain words for a person.
        recommended: True for the one option the installer suggests.
        reason: Why it is, or isn't, the suggestion.
        evidence: Small plain-string facts behind the reason.
    """

    value: str
    label: str
    recommended: bool
    reason: str
    evidence: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Question:
    """A question with its options, the recommended one first.

    Attributes:
        id: Stable question id, such as ``runtime``.
        prompt: The question in plain words.
        options: The answers; ``options[0]`` is the recommended one.
        default: The value of the recommended option.
    """

    id: str
    prompt: str
    options: list[Option]
    default: str


def _question(qid, prompt, options, default=None):
    """Build a Question with the recommended option moved to the front.

    Args:
        qid: The question id.
        prompt: The question text.
        options: Options in their natural order; exactly one is recommended.
        default: The answer to assume when it differs from the recommendation (an existing
            install keeps what the person already chose); defaults to the recommended one.

    Returns:
        The Question (the sort is stable, so the others keep their order).
    """
    ordered = sorted(options, key=lambda o: not o.recommended)
    return Question(qid, prompt, ordered, default or ordered[0].value)


def _finding(findings, key):
    return next((f for f in findings if f.key == key), None)


def _existing_install(findings):
    found = _finding(findings, "existing_install")
    return bool(found and found.ok)


def _started_install(findings):
    """An install that stopped before it was finished: its folder is already chosen."""
    found = _finding(findings, "existing_install")
    return bool(found and found.value == UNFINISHED)


def _mode_question():
    return _question(
        "mode",
        "You already have embeddington. What should happen?",
        [
            Option("update", "Update it", True, "keeps your data and pulls the newest graph", {}),
            Option(
                "repair",
                "Repair it",
                False,
                "re-checks every part, fixes what is broken and brings your data up to date, "
                "as in an update; it takes longer",
                {},
            ),
        ],
    )


def _checks_evidence(checks):
    return {c.name: f"{c.level}: {c.message}" for c in checks}


def _install_dir_question(ctx, install_dir):
    """Ask where to put the clone, checking the candidate (and any folder suggested instead)."""
    shown = str(install_dir) if install_dir else DEFAULT_INSTALL_DIR
    target = Path(install_dir) if install_dir else ctx.home / "embeddington"

    holds_data = disk_room.holds_data(ctx.env, ctx.home)
    disk_usage = windows_side.disk_usage(ctx.run, platform=ctx.platform, env=ctx.env)

    def check(folder):
        return paths.check_install_dir(
            folder,
            home=ctx.home,
            platform=ctx.platform,
            disk_usage=disk_usage,
            holds_data=holds_data,
        )

    checks = check(target)
    refused = [c for c in checks if c.level == "refuse"]
    warned = [c for c in checks if c.level == "warn"]
    first = Option(
        shown,
        f"Install into {shown}",
        not refused,
        refused[0].message if refused else (warned[0].message if warned else "a folder of its own"),
        _checks_evidence(checks),
    )
    options = [first]
    sub = next((c.suggestion for c in refused if c.suggestion), None)
    if sub:
        sub_checks = check(sub)
        options.insert(
            0,
            Option(
                sub,
                f"Install into {sub}",
                not any(c.level == "refuse" for c in sub_checks),
                "a new folder inside it, so nothing already there is touched",
                _checks_evidence(sub_checks),
            ),
        )
    if not any(o.recommended for o in options):
        options[0] = Option(**{**asdict(options[0]), "recommended": True})
    return _question("install_dir", "Where should embeddington live?", options)


def _releases_question(ctx):
    """Which releases a fresh install adds: every offered one by default.

    The prompt lists each release with its status and sizes, the same rows the wizard prints.
    When the release index can't be read (offline, or the launcher can't reach it), "all" is
    the only answer: the install reads the index itself and adds every release it offers.
    """
    prompt = "Which ServiceNow releases should this install hold?"
    try:
        offered = release_choice.read_offered(ctx.http_get)
    except (OSError, ValueError) as exc:
        reason = (
            "the list of releases couldn't be read just now, so the install adds every "
            "release it offers"
        )
        return _question(
            _RELEASES_ANSWER,
            prompt,
            [Option("all", "Every offered release", True, reason, {"error": str(exc)})],
        )
    listed = "; ".join(f"{o.label} ({release_choice.entry_words(o)})" for o in offered)
    options = [
        Option(
            "all",
            release_choice.all_label(offered),
            True,
            "searches can use any of them, and the newest one is followed as it updates",
            {"releases": ", ".join(o.name for o in offered)},
        )
    ]
    options += [
        Option(
            o.name,
            f"{o.label} only",
            False,
            release_choice.entry_words(o),
            {"status": o.status, "frozen_on": o.frozen_on or ""},
        )
        for o in offered
    ]
    return _question(
        _RELEASES_ANSWER,
        f"{prompt} {listed}. Answer all, one name, or names joined by commas. "
        "To add one later: embeddington releases add NAME",
        options,
    )


def _installable(ctx, runtime):
    """True when `RuntimeInstall` could install ``runtime`` on this machine."""
    try:
        RuntimeInstall()._command(ctx, {"runtime": runtime})  # noqa: SLF001 - the shared rule
    except SetupError:
        return False
    return True


def _use_option(best, case):
    """The option to use the runtime that is here, or the one it can't be told about."""
    answers = best.answering
    evidence = {"runtime": best.name if answers or case is None else case.name}
    if best.answer_ms is not None:
        evidence["answered_in"] = f"{best.answer_ms} ms"
    if best.server_version:
        evidence["server"] = best.server_version
    if best.context:
        evidence["context"] = best.context
    name = runtime_name(best.name)
    if answers and (case is None or best.current):
        reason = f"it's running and answered in {best.answer_ms} ms"
        return Option("use", f"Use {name}", True, reason, evidence)
    if answers:
        reason = "it's running, but docker is set to use something else"
        select = docker_case.how_to_select(case, best.context)
        reason = f"{reason}: {select}" if select else f"{reason}. {_said(case)}"
        return Option("use", f"Use {name} (select it first)", True, reason, evidence)
    start = best.name != "unknown" if case is None else not case.install_first
    if case is not None and case.name != "unknown":
        name = runtime_name(case.name)
    elif case is not None and start:
        name = "the one you have"
    if case is None or case.way == docker_case.JOIN_GROUP:
        if best.refuses_user:
            reason = (
                "it's installed and running, but your user may not use it yet: the install says "
                "how to fix that"
            )
            return Option(
                "use", f"Use {name} (it runs, but refuses your user)", start, reason, evidence
            )
    if case is not None and case.install_first:
        # Not the default, but either can be somewhere that nobody thought of.
        elsewhere = "Choose this if you have one somewhere else"
        if case.way == docker_case.GET_COMMAND:
            elsewhere = "Choose this if you have the command somewhere else"
        reason = f"{docker_case.words(case)[0]} {elsewhere}"
        return Option("use", f"Use {name} all the same", False, reason, evidence)
    how = "start and select it first"
    if case is None or case.way != docker_case.SELECT:
        how = "start it first"
    reason = "it's installed, but it isn't running: start it before you go on"
    if case is not None:
        plain = case.way == docker_case.START and case.name != "unknown"
        if not plain or case.windows or case.others:
            reason = _said(case)
    return Option("use", f"Use {name} ({how})", start, reason, evidence)


def _said(case):
    return " ".join(docker_case.words(case)).removesuffix(".")


def _runtime_question(ctx, runtimes):
    """Which runtime to use: the one that is here, also when it is closed, before a new one."""
    ranked = rank_runtimes(runtimes)
    best = ranked[0] if ranked and ranked[0].supported else None
    case = docker_probe.case_in(runtimes)
    options = [_use_option(best, case)] if best is not None else []
    here = any(o.recommended for o in options)
    first = case.install if case is not None else None

    def new(runtime):
        if runtime == "docker-engine" and ctx.platform == "wsl2" and best and best.answering:
            return False  # it answers on the engine's own socket
        return _installable(ctx, runtime) and not installed(runtimes, runtime)

    if new("orbstack"):
        options.append(
            Option(
                "install:orbstack",
                "Install OrbStack",
                not here and first != "colima",
                "a Mac container runtime this installer can set up for you with Homebrew",
                {"platform": ctx.platform},
            )
        )
    if ctx.platform == "darwin" and ctx.which("brew") and not installed(runtimes, "colima"):
        options.append(
            Option(
                "install:colima",
                "Install Colima",
                not here and first == "colima",
                _COLIMA_REASON,
                {"via": "brew"},
            )
        )
    if new("docker-engine"):
        options.append(
            Option(
                "install:docker-engine",
                "Install Docker Engine",
                not here,
                "Docker's own engine for Linux, installed with your package manager",
                {"platform": ctx.platform},
            )
        )
    options.append(
        Option(
            "other",
            "I'll start or install one myself",
            not any(o.recommended for o in options),
            "you stay in charge of the runtime",
            {},
        )
    )
    return _question("runtime", "Which container runtime should run the stack?", options)


def _yes_no(qid, prompt, yes_label, yes_reason, no_reason):
    return _question(
        qid,
        prompt,
        [
            Option("yes", yes_label, True, yes_reason, {}),
            Option("no", "No, skip this", False, no_reason, {}),
        ],
    )


def _updates_questions(ctx, existing):
    """The nightly-update questions; an existing install defaults to what its schedule says."""
    saved = settings.load_or_defaults(ctx)[0].get("updates.time")
    saved = saved if isinstance(saved, str) and saved else None
    default_on, default_time = "on", saved or DEFAULT_UPDATE_TIME
    source, time_source = {}, ""
    if existing:
        name = schedule.scheduler(ctx.run, **ctx.schedule_where)
        installed = schedule.installed_time(ctx.run, **ctx.schedule_where)
        if name:
            place = schedule.place(name)
            where = f"{place}, {installed}" if installed else place
        elif unread := settings.nightly_unread(ctx):
            default_on = "off" if settings.nightly_turned_off(ctx) else "on"
            where = f"{unread} couldn't be read"
        else:
            default_on, where = "off", schedule.missing(ctx.platform, ctx.run, env=ctx.env)
        source = {"source": where}
        default_time = installed or saved or DEFAULT_UPDATE_TIME
        time_source = (
            where if installed else f"your saved settings, {saved}" if saved else "the usual time"
        )
    on = Option(
        "on", "Yes, every night", True, "keeps your graph fresh without you thinking about it", {}
    )
    off = Option(
        "off",
        "No, I'll update by hand",
        False,
        "nothing runs by itself; turn it on later with: "
        "embeddington settings set updates.enabled on",
        {},
    )
    pick = on if default_on == "on" else off
    options = [
        Option(**{**asdict(o), "evidence": {**o.evidence, **source}}) if o is pick else o
        for o in (on, off)
    ]
    time_evidence = {"source": time_source} if existing else {}
    return [
        _question("updates", "Update embeddington every night?", options, default=default_on),
        _question(
            "updates_time",
            "What time should the nightly update run?",
            [
                Option(
                    default_time,
                    f"At {default_time}",
                    True,
                    "a quiet hour, before you start work",
                    time_evidence,
                ),
                Option(
                    "other",
                    "Another time",
                    False,
                    "pick it later with: embeddington settings set updates.time HH:MM",
                    {},
                ),
            ],
        ),
    ]


def _replacing(entry):
    """The answer that replaces somebody else's entry in Claude Code on Windows.

    It stands for the very entry that the question names: the answers can be used much later, or
    again, and by then another one may be there.
    """
    return f"replace:{entry.digest[:6]}"


def _windows_question(qid, found):
    """The question about one Claude on Windows (`windows_claude.Found`)."""
    name, entry = found.name, found.entry
    code = qid == _WINDOWS_CODE
    theirs = entry.whose == windows_claude.OTHER
    if entry.right:
        reason = "it's connected already, and stays so"
    elif known := windows_claude.beforehand(found):
        reason = known
    elif code:
        reason = f"adds one entry, {windows_claude.NAME}, once the server has passed its check"
        if theirs:
            reason = f"its {windows_claude.NAME} entry is replaced by one for this embeddington"
    else:
        reason = "changes one entry in its config file, after showing you the change"
    value = (_replacing(entry) if theirs else "yes") if code else "config"
    label = "Use this embeddington" if theirs else f"Connect {name}"
    no = "what is there stays as it is" if theirs else "you can connect it later"
    evidence = {"entry": entry.says} if entry.says else {}
    return _question(
        qid,
        windows_claude.question(found),
        [
            Option(value, label, not theirs, reason, evidence),
            Option("no", "No, skip this", theirs, no, {}),
        ],
    )


def _questions(ctx, findings, runtimes, *, launcher, install_dir, on_windows):
    questions = []
    existing = _existing_install(findings)
    if existing:
        questions.append(_mode_question())
    elif launcher and not _started_install(findings):
        questions.append(_install_dir_question(ctx, install_dir))
    questions.append(_runtime_question(ctx, runtimes))
    if not existing:
        questions.append(_releases_question(ctx))
    if linux_claude(ctx.which, platform=ctx.platform):
        questions.append(
            _yes_no(
                "claude_code",
                "Connect Claude Code to embeddington?",
                "Connect Claude Code",
                "Claude Code is installed, and this lets it search your graph",
                "you can connect it later",
            )
        )
    desktop = _finding(findings, "claude_desktop")
    if ctx.platform == "darwin" and desktop and desktop.state == "OK":
        questions.append(
            _question(
                "claude_desktop",
                "How should Claude Desktop connect to embeddington?",
                [
                    Option(
                        "extension",
                        "One-click extension",
                        True,
                        "Claude Desktop's own install window does the work",
                        {},
                    ),
                    Option(
                        "config",
                        "Add it to the config file",
                        False,
                        "adds one entry after showing you the change",
                        {},
                    ),
                    Option("no", "No, skip this", False, "you can connect it later", {}),
                ],
            )
        )
    for qid, found in on_windows.items():
        if found.there:
            questions.append(_windows_question(qid, found))
    questions.extend(_updates_questions(ctx, existing))
    bin_dir = ctx.home / ".local" / "bin"
    shell = Path(ctx.env.get("SHELL", "")).name
    if (
        shell in ("bash", "zsh")
        and not path_shim.dir_on_path(bin_dir, ctx.env)
        and not path_shim.has_profile_block(path_shim.profile_path(shell, ctx.home, ctx.platform))
    ):
        questions.append(
            _yes_no(
                "path_entry",
                "Add ~/.local/bin to your PATH so `embeddington` works anywhere?",
                "Add it to my shell profile",
                f"{bin_dir} isn't on your PATH yet; the change is shown to you first",
                "you can run it by its full path instead",
            )
        )
    return questions


def _action(action_id, label, level):
    return {"id": action_id, "label": label, "level": str(level)}


def actions_for_answers(ctx, answers, *, launcher, install_dir=None):
    """List what would happen for a set of answers.

    Args:
        ctx: The EngineContext.
        answers: ``{question id: answer value}``, as the default answers would be. Claude on
            Windows counts only in `Answers` that were given one for it.
        launcher: True for the launcher plan (a first install into a new folder).
        install_dir: The folder asked about, when the launcher plan has one.

    Returns:
        A list of ``{id, label, level}``.
    """
    mode = answers.get("mode")
    actions = []
    if launcher and "install_dir" in answers:
        actions.append(
            _action(
                "clone", f"Download embeddington into {answers['install_dir']}", Level.JUST_DO_IT
            )
        )
    if mode == "update":
        actions.append(_action("update", "Update embeddington", Level.JUST_DO_IT))
    elif mode == "repair":
        actions.append(_action("repair", "Repair embeddington", Level.JUST_DO_IT))
    else:
        actions.append(_action("install", "Install embeddington and start it", Level.JUST_DO_IT))
    runtime = answers.get("runtime", "")
    if runtime == "install:colima":
        actions.append(
            _action(
                "runtime:colima",
                "Colima: the installer shows you the steps and doesn't run them",
                Level.PREVIEW_FIRST,
            )
        )
    elif runtime.startswith("install:"):
        name = runtime.split(":", 1)[1]
        label = f"Install {runtime_name(name)}"
        actions.append(_action(f"runtime:{name}", label, Level.PREVIEW_FIRST))
    if answers.get("claude_code") == "yes":
        actions.append(_action("claude-code", "Connect Claude Code", Level.JUST_DO_IT))
    if answers.get("claude_desktop") in ("extension", "config"):
        actions.append(_action("desktop-config", "Connect Claude Desktop", Level.PREVIEW_FIRST))
    given = {qid: answers[qid] for qid in getattr(answers, "given", ()) if qid in answers}
    if given.get(_WINDOWS_CODE, "no") != "no":
        label = f"Connect {windows_claude.CODE}"
        actions.append(_action("windows-claude-code", label, Level.JUST_DO_IT))
    if given.get(_WINDOWS_DESKTOP) == "config":
        label = f"Connect {windows_claude.DESKTOP}"
        actions.append(_action("desktop-config", label, Level.PREVIEW_FIRST))
    if answers.get("updates") == "on":
        when = answers.get("updates_time", DEFAULT_UPDATE_TIME)
        actions.append(_action("schedule", f"Update every night at {when}", Level.PREVIEW_FIRST))
    if answers.get("path_entry") == "yes":
        actions.append(_action("path-entry", "Add ~/.local/bin to your PATH", Level.PREVIEW_FIRST))
    return actions


def build_install_plan(ctx, *, launcher, install_dir=None, runtimes=None, for_a_run=False):
    """Build the read-only install plan.

    Args:
        ctx: The EngineContext.
        launcher: True when the plan is for the launcher (no clone exists yet).
        install_dir: A folder to ask about instead of ``~/embeddington`` (launcher only).
        runtimes: Container runtimes already sensed (default: sensed and ranked here, once).
        for_a_run: A run follows at once, and a run waits for what is slow. A plan to look at
            has time limits.

    Returns:
        The plan document: ``schema``, ``kind`` ("install-plan"), ``findings``,
        ``questions`` (recommended option first), ``actions`` and ``notes``.

    Raises:
        SetupError: Something it can't do without didn't answer in time.
    """
    if for_a_run:
        return _install_plan(ctx, launcher, install_dir, runtimes)
    with reading.limited(ctx) as ctx:
        return _install_plan(ctx, launcher, install_dir, runtimes)


def _install_plan(ctx, launcher, install_dir, runtimes):
    if runtimes is None:
        runtimes = rank_runtimes(find_runtimes(ctx))
    on_windows = look_at_windows(ctx)
    findings = collect_findings(ctx, runtimes=runtimes, on_windows=on_windows)
    questions = _questions(
        ctx,
        findings,
        runtimes,
        launcher=launcher,
        install_dir=install_dir,
        on_windows=on_windows,
    )
    answers = {q.id: q.default for q in questions}
    notes = []
    if launcher:
        notes.append(
            "Planning may download uv and a Python into ~/.cache/embeddington/ "
            "(or $XDG_CACHE_HOME/embeddington/). Nothing else is changed."
        )
    return {
        "schema": SCHEMA,
        "kind": "install-plan",
        "findings": findings_to_json(findings),
        "questions": [asdict(q) for q in questions],
        "actions": actions_for_answers(ctx, answers, launcher=launcher, install_dir=install_dir),
        "notes": notes,
    }


def render_plan(ctx, doc):
    """Print a plain-words summary of a plan to the console.

    Args:
        ctx: The EngineContext (its console is used).
        doc: The plan from `build_install_plan`.
    """
    from installer.engine import display

    for finding in doc["findings"]:
        display.say(ctx.console, f"{finding['label']}: {finding['value']} [{finding['state']}]")
    for question in doc["questions"]:
        display.say(ctx.console, "")
        display.say(ctx.console, f"{question['id']}: {question['prompt']}")
        for option in question["options"]:
            mark = "*" if option["recommended"] else " "
            display.say(ctx.console, f"  {mark} {option['value']}: {option['reason']}")
    display.say(ctx.console, "")
    for action in doc["actions"]:
        display.say(ctx.console, f"will do ({action['level']}): {action['label']}")
    for note in doc["notes"]:
        display.say(ctx.console, note)


# --- answers ------------------------------------------------------------------------------

# The answers that aren't one of their question's options: a time, the clone's folder,
# and several releases joined by commas.
_TIME_ANSWER = "updates_time"
_NIGHTLY_ANSWERS = ("updates", _TIME_ANSWER)  # what the schedule comes from
_FOLDER_ANSWER = "install_dir"
_RELEASES_ANSWER = "releases"
# Nothing is connected in Windows for a default: these act only when they were given.
_WINDOWS_CODE, _WINDOWS_DESKTOP = "windows_claude_code", "windows_claude_desktop"
_WINDOWS_ANSWERS = (_WINDOWS_CODE, _WINDOWS_DESKTOP)
_REPLACING = re.compile(r"replace:[0-9a-f]{6}")
# Questions that are asked only where there is something to ask about, which another shell may
# see differently: what each takes, and why it isn't asked. ``mode`` isn't one: to repair or
# update what isn't there must not become an install.
SOMETIMES_ASKED = {
    "claude_code": (("yes", "no"), "Claude Code wasn't found"),
    "claude_desktop": (("extension", "config", "no"), "Claude Desktop wasn't found"),
    _WINDOWS_CODE: (("yes", "no"), "Claude Code on Windows wasn't found, or Windows didn't answer"),
    _WINDOWS_DESKTOP: (
        ("config", "no"),
        "Claude Desktop on Windows wasn't found, or Windows didn't answer",
    ),
    "path_entry": (("yes", "no"), "there is nothing to add to your PATH"),
}
_RELEASE_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")


class Answers(dict):
    """Answers by question id (a plain ``dict[str, str]``) that remembers which were given.

    Attributes:
        given: The question ids the caller answered; every other answer came from the
            plan's defaults. A change a person rejected before is proposed again only for
            an answer the caller gave.
        left_out: ``{question id: answer}`` of the answers that were given to a question the
            plan doesn't ask here (`SOMETIMES_ASKED`). They aren't among the answers.
    """

    def __init__(self, values, given, left_out=None):
        """Create the answers.

        Args:
            values: ``{question id: answer}``.
            given: The ids the caller answered.
            left_out: The answers that aren't used here, by question id.
        """
        super().__init__(values)
        self.given = frozenset(given)
        self.left_out = dict(left_out or {})


def _mismatch(friendly, fix):
    return SetupError("EMB-73", friendly, fix)


def _answers_from_file(path):
    """Read ``{question id: answer}`` from a JSON object of text (EMB-73 otherwise)."""
    path = Path(path)
    shape = 'Write the file as one JSON object of text answers, like {"runtime": "use"}.'
    try:
        data = json.loads(path.read_text())
    except OSError as exc:
        raise _mismatch(
            f"Couldn't read the answers file {path}: {exc.strerror or exc}.",
            "Check the path, then run this again.",
        ) from None
    except ValueError:
        raise _mismatch(f"The answers file {path} isn't valid JSON.", shape) from None
    if not isinstance(data, dict):
        raise _mismatch(f"The answers file {path} isn't a JSON object.", shape)
    for key, value in data.items():
        if not isinstance(value, str):
            raise _mismatch(f"In the answers file {path}, the answer to {key} isn't text.", shape)
    # Trimmed exactly as --answer items are, so a file and the command line agree.
    return {key.strip(): value.strip() for key, value in data.items()}


def _answers_from_items(items):
    """Turn ``["question=answer", ...]`` into a dict; EMB-73 names a malformed item."""
    found = {}
    for item in items or ():
        key, sep, value = item.partition("=")
        if not sep or not key.strip():
            raise _mismatch(
                f"The answer {item!r} isn't in the form question=answer.",
                "Write each answer as question=answer, for example runtime=use.",
            )
        found[key.strip()] = value.strip()
    return found


def _not_an_answer(qid, value, choices):
    return _mismatch(f"{value!r} isn't an answer to {qid}.", f"Answer {qid} with {choices}.")


def _checked(question, value):
    """The answer to ``question`` as it will be used; EMB-73 when it isn't one it takes."""
    qid = question["id"]
    allowed = [option["value"] for option in question["options"]]
    if value in allowed:
        return value
    choices = f"one of: {', '.join(allowed)}"
    if qid == _WINDOWS_CODE and (value == "yes" or _REPLACING.fullmatch(value)):
        return value  # for the question as it was: `_connect_windows_code` compares
    if qid == _TIME_ANSWER:
        try:
            return cron.normalize_time(value)
        except ValueError:
            choices = f"a 24-hour time like 06:00, or {choices}"
    if qid == _RELEASES_ANSWER:
        names = list(dict.fromkeys(n.strip() for n in value.split(",") if n.strip()))
        if names and all(n in allowed and n != "all" for n in names):
            return ",".join(names)
        choices = f"all, one release, or releases joined by commas ({', '.join(allowed[1:])})"
    raise _not_an_answer(qid, value, choices)


def _releases_words(value):
    """``all`` or release names joined by commas, de-duplicated (EMB-73 otherwise)."""
    names = list(dict.fromkeys(n.strip() for n in value.split(",") if n.strip()))
    if value.strip() == "all" or (
        names and all(n != "all" and _RELEASE_NAME.fullmatch(n) for n in names)
    ):
        return "all" if value.strip() == "all" else ",".join(names)
    raise _mismatch(
        f"{value!r} isn't an answer to {_RELEASES_ANSWER}.",
        f"Answer {_RELEASES_ANSWER} with all, one release, or releases joined by commas.",
    )


def _as_it_is_now(plan, qid, value):
    """An answer to install a runtime that needs no install any more means using what is here.

    The same answers start the install again after a person approved that runtime, and the
    plan doesn't offer to install it any more.
    """
    offered = {o["value"] for q in plan["questions"] if q["id"] == qid for o in q["options"]}
    if qid != "runtime" or value in offered or not value.startswith("install:"):
        return value
    platform = next(f["evidence"]["platform"] for f in plan["findings"] if f["key"] == "os")
    for_this_one = ("install:orbstack", "install:colima")
    if platform != "darwin":
        for_this_one = ("install:docker-engine",)
    return "use" if value in for_this_one and "use" in offered else value


def parse_answers(plan, items=None, path=None):
    """Check answers against a plan and fill in the ones not given.

    Args:
        plan: The plan from `build_install_plan`.
        items: ``["question=answer", ...]`` (``--answer``); these win over the file.
        path: A JSON file holding one object of ``{"question": "answer"}`` (``--answers``).

    Returns:
        `Answers`: one per question, the plan's default where none was given, plus
        ``install_dir`` and ``releases`` when they were given. ``updates_time`` takes any
        24-hour time (stored as ``HH:MM``), ``install_dir`` any folder, and ``releases``
        ``all`` or offered names joined by commas (any well-formed names when the plan
        doesn't ask it, since the install checks them against the index); every other
        answer must be one of its question's options (``windows_claude_code`` also takes the
        yes to what its question was before). An answer to a question that this
        shell doesn't ask (`SOMETIMES_ASKED`) is in ``left_out`` instead: the answers may
        come from a run that another shell started.

    Raises:
        SetupError: EMB-73 for a question the plan doesn't know, a ``mode`` it doesn't ask
            for, an answer that isn't one of its question's options, a malformed
            item, or a file that isn't a JSON object of text.
    """
    questions = {q["id"]: q for q in plan["questions"]}
    raw = _answers_from_file(path) if path is not None else {}
    raw.update(_answers_from_items(items))
    answers, left_out = {}, {}
    for key, value in raw.items():
        if key == _FOLDER_ANSWER:
            # Always accepted: the launcher asks it before the clone exists, and
            # apply_install only checks that it names this clone.
            if not value:
                raise _mismatch(
                    "The answer to install_dir is empty.",
                    "Answer install_dir with the folder embeddington is in.",
                )
            answers[key] = value
        elif key in questions:
            answers[key] = _checked(questions[key], _as_it_is_now(plan, key, value))
        elif key == _RELEASES_ANSWER:
            # No releases question: an install whose first try stopped after it began (so
            # it now reads as existing) can still be a fresh install that adds what was
            # answered. The names are checked against the index when it is read.
            answers[key] = _releases_words(value)
        elif key in SOMETIMES_ASKED:
            allowed, _why = SOMETIMES_ASKED[key]
            replacing = key == _WINDOWS_CODE and _REPLACING.fullmatch(value)
            if value not in allowed and not replacing:
                raise _not_an_answer(key, value, f"one of: {', '.join(allowed)}")
            left_out[key] = value
        else:
            answerable = [*questions, *([] if _FOLDER_ANSWER in questions else [_FOLDER_ANSWER])]
            raise _mismatch(
                f"The install plan has no question called {key!r}.",
                f"Answer only these: {', '.join(answerable)}.",
            )
    given = set(answers)
    for qid, question in questions.items():
        answers.setdefault(qid, question["default"])
    return Answers(answers, given, left_out)


# --- apply --------------------------------------------------------------------------------

OTHER_RUNTIME = "Start or install a container app, then run this again."
DESKTOP_CLICK = "Claude Desktop: Click Install in Claude Desktop's window to add embeddington."
_DONE = {
    "update": "Updated embeddington.",
    "repair": "Repaired embeddington: every part was re-checked.",
}
# How `cli`'s update begins the line that says that the code stayed as it was.
_NO_NEW_CODE = "git pull failed"
_THE_REST = "The rest was updated: the containers, the data and the settings."
_INSTALLED = "Installed embeddington and started it."


def colima_steps():
    """The installer's manual Colima steps, word for word, as plain lines; the fix last.

    Returns:
        The lines the Docker ladder prints when Colima is picked, without markup, then
        its fix sentence.
    """
    from rich.text import Text

    plain = Text.from_markup(docker_ladder.COLIMA_STEPS).plain
    return [*plain.splitlines(), docker_ladder.COLIMA_FIX]


def _no_answer(*_args):
    """A prompt reader that never waits: an unattended run takes every default."""
    return ""


def _no_proposal(_kind, _params, _why):
    """A ``propose`` that queues nothing: every preview-first change comes from an answer."""
    return None


class _Job:
    """One apply: the receipt, the changes left waiting, and the error cards raised."""

    def __init__(self, ctx, given):
        self.ctx = ctx
        self.given = given
        self.receipt = []
        self.pending = []
        self.errors = []
        self.warnings = []
        self.failed = False
        self.held = False  # stopped to wait for a person, with nothing to approve
        self.wiring = None  # Claude Code's WiringResult, when the answers connect it
        self.import_result = None  # the wizard's last run_import result, kept by the run
        self.new_qdrant_key = False  # starting the containers gave Qdrant its key
        self.releases_answer = None  # the releases answer, to say when the run didn't use it

    def error(self, err):
        """Journal and report a SetupError raised by the apply itself."""
        cards.record(
            self.ctx.state_dir(),
            err,
            flow="install",
            at=self.ctx.now().isoformat(timespec="seconds"),
        )
        self.errors.append(cards.card(err))
        self.receipt.append(f"{err.code}: {err.friendly}")

    def propose(self, kind, params, why, *, answered, say_rejected=True):
        """Propose a preview-first change for a person to approve.

        A change asked for by an answer the caller gave goes in even if a person rejected
        it before (someone asked again); one that comes from the plan's defaults leaves
        that "no" standing.

        Args:
            kind: The change kind.
            params: Its params.
            why: The reason shown with it.
            answered: The question ids the change comes from.
            say_rejected: Whether the receipt says a change rejected before wasn't
                proposed again (off when the caller says it in its own words).

        Returns:
            The Proposal, or None when proposing it raised (the card is recorded).
        """
        from installer.engine import pending

        explicit = self._explicit(answered)
        if explicit:
            declined.said_yes(self.ctx.state_dir(), kind, params)
        elif declined.stands(self.ctx.state_dir(), kind, params):
            self.receipt.append(
                f"Not proposed again: you said no to {kind} before. Answer {answered[0]} "
                "yourself to ask for it again."
            )
            return None
        try:
            proposal = pending.propose(
                self.ctx, kind, params, why=why, skip_if_rejected=not explicit
            )
        except SetupError as err:
            if err.code == "EMB-62" and kind.startswith("schedule-"):
                self.schedule_stuck(err)
            elif answered == (_WINDOWS_DESKTOP,):  # the install itself worked
                said = f"{err.code}: {err.friendly} {err.fix}"
                self.receipt.append(f"{windows_claude.DESKTOP}: not connected. {said}")
            else:
                self.error(err)
            return None
        title = str(proposal.preview.get("title", kind))
        if proposal.status == "pending":
            entry = {"id": proposal.id, "title": title}
            if entry not in self.pending:
                self.pending.append(entry)
                self.receipt.append(
                    f"Waiting for you: {title}. Approve it in your own terminal: "
                    f"{path_shim.approve_command(proposal.id, self.ctx.env)}"
                )
        elif proposal.status == "rejected":
            if not say_rejected:
                return proposal
            self.receipt.append(
                f"Not proposed again: {title} was rejected before ({proposal.id}). "
                f"Answer {answered[0]} yourself to ask for it again."
            )
        else:
            self.in_place(kind, pending.left_out(self.ctx, kind, params))
        return proposal

    def would_wait(self, kind, params, *, answered):
        """Whether `propose` would leave this change waiting now; asking does nothing.

        Args:
            kind: The change kind.
            params: Its params.
            answered: The question ids the change comes from.

        Returns:
            True when it would. False also when proposing it would raise.
        """
        from installer.engine import pending

        explicit = self._explicit(answered)
        if not explicit and declined.stands(self.ctx.state_dir(), kind, params):
            return False
        try:
            return pending.would_wait(self.ctx, kind, params, skip_if_rejected=not explicit)
        except SetupError:
            return False  # `propose` says it, after the run

    def _explicit(self, answered):
        """Whether the caller gave one of these answers, rather than the plan's defaults."""
        return any(key in self.given for key in answered)

    def in_place(self, kind, left=()):
        """Receipt a change that has nothing left to do, and ``left``: what that doesn't cover."""
        said = f"Nothing to change for {kind}: it's already in place."
        self.receipt.append(" ".join([said, *left]))

    def schedule_stuck(self, err):
        """Receipt a schedule that can't be changed from here: said, not a failed run."""
        self.receipt.append(f"{err.code}: {err.friendly} {err.fix}")


def _say_left_out(job, left_out):
    """Receipt, in one line, the answers to questions that aren't asked here."""
    if left_out:
        why = "; ".join(f"{qid} ({SOMETIMES_ASKED[qid][1]})" for qid in sorted(left_out))
        job.receipt.append(f"Left out of your answers, as it isn't asked here: {why}.")


def _say_defaults(job, answers):
    """Receipt, in one line, the questions that took their default for want of an answer.

    Those about Claude on Windows took none: `_claude_on_windows` says so.
    """
    unused = {_TIME_ANSWER} if answers.get("updates") == "off" else set()
    open_ones = sorted(set(answers) - set(job.given) - unused - set(_WINDOWS_ANSWERS))
    if open_ones:
        named = ", ".join(f"{qid} ({answers[qid]})" for qid in open_ones)
        job.receipt.append(f"Your answers had none for these, so the default was used: {named}.")


def check_folder(ctx, answers, given):
    """Check that a given ``install_dir`` is this clone; this never moves or clones.

    Args:
        ctx: The EngineContext.
        answers: From `parse_answers`.
        given: The ids the caller answered.

    Raises:
        SetupError: EMB-73 when it is another folder.
    """
    if _FOLDER_ANSWER not in given:
        return
    folder = answers[_FOLDER_ANSWER]
    if paths.same_folder(folder, ctx.repo_root, home=ctx.home, platform=ctx.platform):
        return
    raise _mismatch(
        f"The answers install into {folder}, but this embeddington is in {ctx.repo_root}. "
        "Nothing was moved or copied.",
        f"Run install --answers from the embeddington in {folder}, or answer "
        f"install_dir={ctx.repo_root}.",
    )


def _runtime_holds(job, runtime):
    """Act on the runtime answer; True when the run stops here, before the wizard.

    It stops to wait for a person (a runtime to install, Colima's manual steps, another
    container app), or as failed when the answer came from the plan's default and a person
    said no to installing that runtime before: without one the run could only fail later.
    """
    if runtime == "install:colima":
        job.receipt.extend(colima_steps())
        job.held = True
        return True
    if runtime == "other":
        job.receipt.append(OTHER_RUNTIME)
        job.held = True
        return True
    if not runtime.startswith("install:"):
        return False
    name = runtime.split(":", 1)[1]
    proposal = job.propose(
        "runtime-install",
        {"runtime": name},
        f"No container runtime answers here, and the install answers chose {name}.",
        answered=("runtime",),
        say_rejected=False,
    )
    if proposal is None:  # proposing it raised; the card is recorded
        return True
    if proposal.status == "pending":
        job.receipt.append("Nothing else was done. Once it's installed, run this again.")
        return True
    if proposal.status == "rejected":
        job.failed = True
        job.receipt.append(
            f"A container app is needed, and you said no to installing "
            f"{runtime_name(name)} earlier ({proposal.id}). Start or install "
            f"one, then run this again. To be asked again, answer runtime={runtime}."
        )
        return True
    return False  # already in place: a runtime answers by now


def _wizard_steps(ctx, argv, deps):
    """The wizard's steps, the command runner they share, and this run's log (or None).

    Injected steps run on ``ctx.run`` and keep no log. The production ones run through a
    journaled ``ctx.run``, exactly as the wizard's own would, and are built proposing
    nothing: the Docker ladder's ``propose`` is bound when they are built, so swapping
    ``propose`` in a copy later (`_for_this_run`) would not reach it.
    """
    if deps is not None:
        return dict(deps), ctx.run, None
    from installer import cli, runlog, stack

    log = runlog.open_log(ctx.state_dir())
    consumer = ctx.repo_root / "consumer"
    redact = runlog.redactor(lambda: stack._known_passwords(consumer, env=ctx.env))
    run = runlog.wrap(ctx.run, log, redact=redact)
    args = cli._build_parser().parse_args(argv)
    steps = cli._production_deps(
        ctx.repo_root,
        args,
        run,
        lambda text: runlog.note(log, text, redact=redact),
        propose=_no_proposal,
    )
    return steps, run, log


def _close(log):
    if log is not None:
        log.close()


def _for_this_run(ctx, plan, answers, steps, run, job):
    """The wizard's steps for this run: it proposes nothing itself, and Claude follows answers.

    Every preview-first change comes from the answers, so the wizard's own unattended
    proposals (the schedule and the PATH entry, which the flows make through
    ``deps["propose"]``) are silenced here, and its Claude Desktop offer is never made.
    Asked for the schedule, it only says whether `_after_the_run` will leave one waiting, and
    ``waits_later`` says it for each step, so that the steps and the history say so too: a run
    that stops proposes nothing.
    The Docker ladder's proposal is bound when the steps are built, so it is silenced
    there: `_wizard_steps` builds the production steps with `_no_proposal`, and injected
    steps bring their own ladder. Claude Code is connected or skipped as answered;
    connecting it is just-do-it: the server's deps are installed and verified as under
    ``--yes``, then it is registered for every directory.
    """
    from installer import claude_step, desktop

    inner = dict(steps)
    releases = answers.get(_RELEASES_ANSWER)
    job.releases_answer = releases
    run_import = steps["run_import"]

    def import_and_keep(*a, **kw):
        if releases is not None:  # a fresh install adds what was answered, not the picker's
            kw = {**kw, "releases": releases}
        job.import_result = None  # a retried import's earlier result isn't this run's
        job.import_result = run_import(*a, **kw)  # which releases failed, for the receipt
        return job.import_result

    def start_containers(console):
        new_key = steps["compose_up"](console)
        job.new_qdrant_key = job.new_qdrant_key or bool(new_key)
        return False  # the receipt of this run says it, not the wizard's words in the log

    def schedule_waits(kind, _params, _why):
        return kind if waits_later("updates") == kind else None

    def waits_later(step):
        """The kind of the change that this step's answer will leave waiting, or None."""
        try:
            return forecast(step)
        except Exception:  # noqa: BLE001 - it only words a step; `_after_the_run` says it
            return None

    def forecast(step):
        if step == "updates":
            change = _schedule_change(ctx, plan, answers, run, job)
        elif step == "command" and answers.get("path_entry") == "yes":
            change = _PATH_CHANGE
        elif step == "claude" and answers.get("claude_desktop") == "config":
            change = _DESKTOP_CHANGE
        elif step == "claude" and _asked_for(job, answers, _WINDOWS_DESKTOP):
            change = _WINDOWS_DESKTOP_CHANGE
        else:
            change = None
        if change is None:
            return None
        kind, params, answered = change
        return kind if job.would_wait(kind, params, answered=answered) else None

    inner["run_import"] = import_and_keep
    inner["compose_up"] = start_containers
    inner["propose"] = schedule_waits
    inner["waits_later"] = waits_later
    inner["waiting"] = lambda: []
    inner["has_terminal"] = lambda: False
    inner["offer_desktop"] = lambda _console, _input_fn: desktop.DesktopResult("skipped", False)

    def no_claude(_console, _yes, _input_fn):
        return claude_step.WiringResult("skipped", "not-run", "not-offered")

    choice = answers.get("claude_code")
    # Without a Claude Code in here the wizard would only look at Windows, as is done after it.
    if choice == "no" or (choice is None and ctx.platform == "wsl2"):
        inner["claude_wiring"] = no_claude
    elif choice == "yes":
        wire, how = steps["claude_wiring"], {}
        if ctx.platform == "wsl2":
            # `_claude_on_windows` connects those, and goes by this step's check of the server.
            wanted = any(_asked_for(job, answers, qid) for qid in _WINDOWS_ANSWERS)
            how = {"windows": False, "handshake": wanted}

        def connect(console):
            wiring = wire(console, True, _no_answer, **how)
            if wiring.verify == "verified":
                stuck = claude_step.register_user_scope(run, ctx.repo_root)
                wiring = replace(wiring, registration="registered" if stuck else "failed")
            job.wiring = wiring
            return wiring

        inner["claude_wiring"] = lambda console, _yes, _input_fn: connect(console)
        inner["ensure_claude_wiring"] = connect
    return inner


def _run_wizard(ctx, job, argv, steps, mode, log, on_step=None):
    """Run the wizard unattended; True when it finished without an error.

    A run that finished with failed releases counts as finished (R79, R81): its exit is 1,
    but nothing stopped it, so its receipt names each failed release with its card and the
    steps after the run still go ahead.
    """
    from installer import cli, runlog, stack

    raised, printed = [], []
    with cards.warned() as warned:
        code = cli.main(
            argv,
            console=ctx.console,
            deps=steps,
            input_fn=_no_answer,
            on_error=raised.append,
            on_step=on_step,
            on_receipt=printed.extend,
        )
    for one in warned:
        job.warnings.append({key: one[key] for key in one if key not in ("at", "flow")})
    earlier = len(job.errors)
    if any(err.code == "EMB-36" for err in raised) and _certificate_holds(job):
        return False
    no_certificate = job.errors[earlier:]  # shown after the run's own card
    del job.errors[earlier:]
    for err in raised:  # the wizard already put its card in the errors journal
        runlog.note(log, f"{err.code} {err.friendly}")
        job.errors.append(cards.card(err))
        job.receipt.append(f"The run stopped: {err.code} {err.friendly}")
        job.receipt.append(f"To fix it: {err.fix}")
    if raised:
        # What the run had to say without its receipt. `job.new_qdrant_key` has that note.
        job.receipt += [line for line in printed if stack.KEY_NOTE not in line]
    job.errors.extend(no_certificate)
    if raised:
        _say_gathered_releases(job, raised)
    # What an update says before its first result: the code or packages that it couldn't bring.
    missed = list(itertools.takewhile(lambda line: not line.startswith("Data:"), printed))
    old_code = any(line.startswith(_NO_NEW_CODE) for line in missed)
    if code == 0 and not raised:
        if old_code:
            again = path_shim.person_command("update", env=ctx.env)
            job.receipt += [*missed, f"{_THE_REST} To try for the new code again, run: {again}"]
        else:
            job.receipt += [_DONE.get(mode, _INSTALLED), *missed]
        _say_warnings(job)
        _say_newer_data(job, mode)
        _say_release_notes(job)
        return True
    failed_releases = [] if raised else _failed_releases(job.import_result)
    if failed_releases:
        # R79: the run finished and only releases failed (the wizard exits 1 for that,
        # R76). Name each with its card; the steps after the run still go ahead.
        job.receipt += missed
        _say_failed_releases(job, mode, failed_releases)
        _say_warnings(job)
        _say_newer_data(job, mode)
        _say_release_notes(job)
        return True
    job.failed = True
    _say_newer_data(job, mode)
    if not raised:
        job.receipt.append("The run didn't finish, and it gave no error.")
    if log is not None and log.enabled:
        job.receipt.append(f"A log of this run is at {runlog.log_path(ctx.state_dir())}.")
    return False


def _certificate_holds(job):
    """After EMB-36: propose trusting the network's certificate. True when that waits.

    The run then stops for a person, as it does for a runtime to install, not as failed.
    """
    proposal = job.propose(
        "company-certificate",
        {},
        "The search model can't download on this network.",
        answered=(),
        say_rejected=False,
    )
    if proposal is None or proposal.status != "pending":
        return False
    job.receipt.append(
        "The search model can't download: this network signs secure traffic with its own "
        "certificate. Once you've approved it, run this again."
    )
    return True


def _say_gathered_releases(job, raised):
    """A stopped run's release cards gathered before it stopped (R83), in errors and receipt.

    They are the import's failed releases (a later step stopped the run) and the other
    releases' cards a fresh install that added nothing raised with its first. The wizard
    journaled each, so they are not journaled again here.
    """
    gathered = [row["card"] for row in _failed_releases(job.import_result) if row.get("card")]
    gathered += [other for err in raised for other in getattr(err, "other_cards", ())]
    if gathered:
        job.receipt.append("Also failed in this run:")
    for err in gathered:
        job.errors.append(cards.card(err))
        job.receipt.append(f"{err.code}: {err.friendly}")
        job.receipt.append(f"To fix it: {err.fix}")


_WARNED_OF = {
    "EMB-51": "the packages of Claude's server couldn't be installed.",
    "EMB-52": "the check of the Claude tools failed.",
}


def _say_warnings(job):
    """Receipt what an update warned of: only its step for the Claude tools does."""
    for one in job.warnings:
        job.receipt.append(f"A warning: {_WARNED_OF[one['code']]}")
        job.receipt.append(f"{one['code']}: {one['summary']}")
        job.receipt.append(f"To fix it: {one['fix']}")


def _say_newer_data(job, mode):
    """Receipt the newer data a repair brought: it brings that as an update does.

    Only a repair says it here; an update is run for its data.
    """
    said = brought_up_to_date(job.import_result) if mode == "repair" else None
    if said:
        job.receipt.append(said)


def brought_up_to_date(result, *, forced=False):
    """The sentence that names the newer data an import brought to an install that had data.

    It names only what is whole: a release's updates, a release that was added because the
    install follows the current one, one whose data was gone and was downloaded again, and on
    the single-release feed the updates and a new baseline. A release that failed isn't named,
    also when it broke off after its first update: its own lines say what happened. Nor is one
    the first install chose and couldn't add until now: it wasn't there to bring up to date.

    Args:
        result: What ``import_step.run_import`` returned, or None when it didn't end.
        forced: The baseline was asked for (``--force-baseline``). It can be the same one
            again, so the sentence then says that the data was restored from it.

    Returns:
        The sentence, or None when the import brought nothing newer.
    """
    result = result or {}
    doc = result.get("releases")
    if doc:
        first_adds = doc.get("still_to_add", [])
        named = []
        for row in doc.get("outcomes", []):
            if row["outcome"] == "updated":
                named.append(f"{row['release']} ({_updates(row['applied'])})")
            elif row["outcome"] == "added" and row["release"] not in first_adds:
                named.append(f"{row['release']} (added)")
            elif row["outcome"] == "refilled":
                named.append(f"{row['release']} (downloaded again)")
        return f"Your data was brought up to date: {', '.join(named)}." if named else None
    baseline = result.get("mode") == "baseline"
    updates = [_updates(result["applied"])] if result.get("applied") else []
    if baseline and forced:
        return f"Your data was restored from the baseline{''.join(f' ({u})' for u in updates)}."
    brought = ["a new baseline", *updates] if baseline else updates
    return f"Your data was brought up to date ({', '.join(brought)})." if brought else None


def _updates(count):
    return f"{count} update" if count == 1 else f"{count} updates"


def _say_release_notes(job):
    """Receipt the release run's notes (a half-added release finished first, R85; a step
    that only warned), as the wizard's own receipt shows them."""
    doc = (job.import_result or {}).get("releases") or {}
    job.receipt.extend(f"Note: {warning}" for warning in doc.get("warnings", []))
    unused = _unused_releases_answer(job)
    if unused:
        job.receipt.append(unused)


def _unused_releases_answer(job):
    """The receipt line for a releases answer this run didn't use (Minor 3), or None.

    The answer chooses a fresh install's releases. An install that already exists updates
    what it holds and never reads it, so a caller that answered it would otherwise believe
    the releases were added: the line says it wasn't used and names what adds them.
    """
    answer, result = job.releases_answer, job.import_result
    doc = (result or {}).get("releases") or {}
    if answer is None or result is None or "chosen" in doc:
        return None
    if result.get("mode") == "releases":
        # An install whose first try stopped part way adds what that try recorded, so a
        # release the run updated or added was honoured: only the others go unused.
        rows = doc.get("outcomes", [])
        ran = {row.get("release") for row in rows}
        names = [n for n in answer.split(",") if n != "all" and n not in ran]
        if answer != "all" and not names:
            return None
        # "all" can't be filtered against the index, but a run that added a release did
        # what it asked for (#195).
        if answer == "all" and any(row.get("outcome") == "added" for row in rows):
            return None
        adds = ", then ".join(f"embeddington releases add {n}" for n in names or ["NAME"])
        how = f"To add a release to it: {adds} (embeddington releases list shows what is offered)."
    else:
        how = (
            "To move it to per-release feeds with those releases: "
            f"embeddington releases migrate --releases {answer}."
        )
    return (
        f"Note: the releases answer ({answer}) wasn't used: it chooses a new install's "
        f"releases, and this install already exists. {how}"
    )


def _failed_releases(result):
    """The rows of the releases that failed, or are left incomplete, in a run's import result."""
    outcomes = ((result or {}).get("releases") or {}).get("outcomes", [])
    return [row for row in outcomes if row.get("outcome") == "failed" or row.get("card")]


def _say_failed_releases(job, mode, rows):
    """Receipt a run that finished with releases that failed or are incomplete (exit 1).

    Each one is named, with its card.
    """
    what = {"update": "update", "repair": "repair"}.get(mode, "install")
    names = ", ".join(row["release"] for row in rows)
    failed = all(row.get("outcome") == "failed" for row in rows)
    if len(rows) == 1:
        said = f"a release {'failed' if failed else 'is still incomplete'}"
    else:
        count = release_choice.count_word(len(rows))
        said = f"{count} releases {'failed' if failed else 'failed or are still incomplete'}"
    job.receipt.append(f"The {what} finished, but {said}: {names}.")
    for row in rows:
        err = row.get("card")
        if err is None:
            job.receipt.append(f"{row['release']}: failed")
            continue
        job.errors.append(cards.card(err))  # the wizard journaled it: not again here
        job.receipt.append(f"{err.code}: {err.friendly}")
        job.receipt.append(f"To fix it: {err.fix}")
    job.failed = True  # exit 1, as the wizard's own exit says, even for a row with no card


def _claude_code_line(answers, job):
    """The receipt's Claude Code line, from what connecting it proved."""
    from installer.claude_step import USER_SCOPE_NAME, WHERE_TO_LOOK

    choice, wiring = answers.get("claude_code"), job.wiring
    if choice == "no":
        job.receipt.append("Claude Code: not connected, as answered.")
    elif choice != "yes" or wiring is None:
        return
    elif wiring.registration == "registered":
        job.receipt.append(f"Claude Code: connected, in every directory: {WHERE_TO_LOOK}.")
    elif wiring.verify == "verified":
        job.receipt.append(
            f"Claude Code: the server works, but registering {USER_SCOPE_NAME} didn't stick. "
            "Run embeddington-setup to try again."
        )
    else:
        job.receipt.append(
            f"Claude Code: not connected; the server check said {wiring.verify}. "
            "Run embeddington-setup to try again."
        )


def _desktop(ctx, answers, steps, run, job):
    """Claude Desktop as answered: open the extension's install window, or propose the config.

    Either way the server needs its own dependencies, and asking for Desktop is consent
    to installing them. The extension is opened only after the server passes its check,
    and nothing waits for the click. An ``extension`` that only came from the plan's
    default leaves Desktop alone when it is already wired or a person said no to it
    before, as an update does, and when its config runs another folder's server: the
    extension would come beside that one. One given by name always runs.
    """
    from installer import desktop, update_record

    choice = answers.get("claude_desktop")
    if choice not in ("extension", "config"):
        return
    later = f"Later, run: {desktop.OFFER_COMMAND}"
    if choice == "extension" and "claude_desktop" not in job.given:
        # Only the plan's default asked for it: leave Desktop as the update flow would.
        status = steps["desktop_status"]()
        if status != "not wired":
            job.receipt.append(
                f"Claude Desktop: left as it is ({status}); its install window wasn't "
                "opened. Answer claude_desktop=extension to open it anyway."
            )
            return
        if steps["desktop_declined"]():
            job.receipt.append(
                "Claude Desktop: not set up, because you said no to it before. Answer "
                "claude_desktop=extension to set it up anyway."
            )
            return
        entry = desktop.config_entry(ctx.home / desktop.CONFIG_RELPATH, ctx.repo_root)
        if entry is not None and entry.whose == desktop.ANOTHER_INSTALL:
            job.receipt.append(
                "Claude Desktop: left as it is; its config is set to run the embeddington in "
                f"{entry.folder}. To point it at this one, run: {desktop.OFFER_COMMAND}"
            )
            return
    if not steps["mcp_deps_installed"]() and steps["resync_mcp_deps"](ctx.console) == "failed":
        job.receipt.append(
            f"Claude Desktop: not set up; the server's dependencies didn't install (EMB-51). "
            f"{later}"
        )
        return
    if choice == "config":
        kind, params, answered = _DESKTOP_CHANGE
        job.propose(kind, params, "Connect Claude Desktop to embeddington.", answered=answered)
        return
    status, _detail = steps["smoke_test_server"]()
    if status != "ok":
        job.receipt.append(
            f"Claude Desktop: the server check failed ({status}), so its install window "
            f"wasn't opened. {later}"
        )
        return
    try:
        version = update_record.clone_version(ctx.repo_root, run)
        bundle = desktop.build_bundle(
            ctx.repo_root, ctx.state_dir() / "desktop", version, home=ctx.home
        )
    except OSError as exc:
        job.receipt.append(
            f"Claude Desktop: couldn't write the extension ({exc.strerror or exc}). {later}"
        )
        return
    if not desktop.open_bundle(run, bundle):
        job.receipt.append(f"Claude Desktop: macOS wouldn't open {bundle}. {later}")
        return
    job.receipt.append(DESKTOP_CLICK)


def _asked_for(job, answers, qid):
    """Whether a person answered that this Claude on Windows is to be connected."""
    return qid in job.given and answers.get(qid, "no") != "no"


def _claude_on_windows(ctx, answers, steps, run, job):
    """Claude on Windows as answered: Claude Code at once, Claude Desktop by a change that waits.

    Without an answer nothing is connected there, and the receipt says how to do it. Only our entry
    in Claude Code is repaired all the same, by an update and by a repair. It looks at Windows
    again, because the run can have taken an hour since the plan.
    """
    if ctx.platform != "wsl2":
        return
    from installer.engine import pending

    where = {"env": ctx.env, "home": ctx.home}
    seen = windows_side.look(run, platform=ctx.platform, env=ctx.env, sleep=ctx.sleep)
    both = dict(
        zip(_WINDOWS_ANSWERS, windows_claude.find(run, seen, ctx.repo_root, **where), strict=True)
    )
    if seen.facts is None:
        says = both[_WINDOWS_CODE].entry.says
        job.receipt.append(windows_claude.silence_line(says, ctx.env))
        return
    _as_answered(ctx, answers, both, seen, steps, run, job)
    left = pending.left_out(ctx, "desktop-config", {})
    if left and not any(left[0] in line for line in job.receipt):
        job.receipt.extend(left)


def _as_answered(ctx, answers, both, seen, steps, run, job):
    """`_claude_on_windows` for a Windows that answered: ``both`` is ``{question id: Found}``."""
    later, where = windows_claude.later(env=ctx.env), {"env": ctx.env, "home": ctx.home}
    repairs = answers.get("mode") in ("update", "repair")
    wanted, outdated, unanswered = [], [], []
    for qid, found in both.items():
        if _asked_for(job, answers, qid) and found.there:
            wanted.append(qid)
        elif qid in job.given and qid in answers and found.there:
            job.receipt.append(f"{found.name}: left as it is, as answered.")
            if qid == _WINDOWS_CODE:
                windows_claude.told(**where)
        elif qid in job.given and qid in answers and found.there is False:
            job.receipt.append(f"{found.name}: not found any more, so nothing was changed.")
        elif repairs and qid == _WINDOWS_CODE and windows_claude.needs_repair(found, **where):
            # An update has done its repair by now. What came of it is in the receipt then.
            if not any(found.name in line for line in job.receipt):
                outdated.append(qid)
        elif found.outdated:
            outdated.append(qid)
        elif found.there and not found.entry.right:
            unanswered.append(found.name)
    if unanswered:
        job.receipt.append(
            f"{' and '.join(unanswered)}: not connected yet. That takes your yes: {later}"
        )
    if outdated and not repairs:
        names = " and ".join(both[qid].name for qid in outdated)
        job.receipt.append(f"{names}: out of date. To repair that after your yes, {later}")
        outdated = []
    if not wanted and not outdated:
        return
    stuck = _server_stuck(ctx, steps, job)
    if stuck:
        for found in (both[qid] for qid in both if qid in (*wanted, *outdated)):
            so = "out of date, and not repaired" if found.outdated else "not connected"
            said = f"{so}, because {stuck}. Once the server works, {later}"
            if found.entry.right:
                said = f"connected already, but {stuck}."
            job.receipt.append(f"{found.name}: {said}")
        return
    if _WINDOWS_CODE in wanted:
        _connect_windows_code(ctx, answers[_WINDOWS_CODE], seen, run, job)
    if _WINDOWS_DESKTOP in wanted:
        kind, params, answered = _WINDOWS_DESKTOP_CHANGE
        why = f"Connect {windows_claude.DESKTOP} to embeddington."
        job.propose(kind, params, why, answered=answered)
    if _WINDOWS_CODE in outdated:
        _repair_windows_code(ctx, run, job)
    if _WINDOWS_DESKTOP in outdated:
        job.receipt.append(
            f"{windows_claude.DESKTOP}: out of date. I change its file only with your yes: "
            f"{windows_claude.propose_line(env=ctx.env)}"
        )


def _repair_windows_code(ctx, run, job):
    """Repair our entry in Claude Code on Windows as an update does, and receipt it.

    It doesn't count as having told of an entry that it lost: the status goes on saying that.
    """

    def stopped(done):
        for line in windows_claude.repair_lines(done):
            ctx.console.print(line, markup=False, highlight=False, soft_wrap=True)

    where = {"platform": ctx.platform, "env": ctx.env, "home": ctx.home}
    done = windows_claude.refresh(run, ctx.repo_root, on_stop=stopped, **where)
    name = windows_claude.CODE
    if done.code == "refreshed":
        job.receipt.append(f"{name}: its entry was out of date. I repaired it.")
    elif done.code in ("unknown", "unreadable"):
        job.receipt.append(
            f"{name}: not repaired, because of this: {done.code_says}. To try again, "
            f"{windows_claude.later(env=ctx.env)}"
        )
    else:
        job.receipt.extend(windows_claude.repair_lines(done))


def _server_stuck(ctx, steps, job):
    """Why Claude can't use the server, or None. Goes by this run's own check when it made one."""
    packages = "the server's packages couldn't be installed (EMB-51)"
    wiring = job.wiring
    if wiring is not None:
        if wiring.deps == "failed":
            return packages
        if wiring.verify not in ("verified", "not-run"):
            return f"the server check failed ({wiring.verify})"
        if wiring.verify == "verified" and wiring.handshake:
            return None
    if not steps["mcp_deps_installed"]() and steps["resync_mcp_deps"](ctx.console) == "failed":
        return packages
    status, _detail = steps["smoke_test_server"]()
    return None if status == "ok" else f"the server check failed ({status})"


def _connect_windows_code(ctx, answer, seen, run, job):
    """Connect Claude Code on Windows, and receipt it. Only the entry that was named is replaced."""
    from installer.claude_step import WHERE_TO_LOOK

    name, where = windows_claude.CODE, {"env": ctx.env, "home": ctx.home}
    before = windows_claude.code_entry(run, seen, ctx.repo_root, **where)
    named = before.whose == windows_claude.OTHER and answer == _replacing(before)
    shown = before if named else None
    done, now = windows_claude.connect_shown(run, seen, ctx.repo_root, shown, **where)
    if now.whose in (windows_claude.OURS, windows_claude.OTHER):
        windows_claude.told(**where)  # an entry that a repair lost is back
    if done == "registered":
        job.receipt.append(f"{name}: connected, in every directory: {WHERE_TO_LOOK}.")
    elif done == "other":
        job.receipt.append(
            f"{name}: not connected. Its {windows_claude.NAME} entry runs {_runs(now)}. Your "
            "answer wasn't about that one, so I left it alone. To use this embeddington instead, "
            f"{windows_claude.later(env=ctx.env)}"
        )
    else:
        job.receipt.append(f"{name}: not connected, because I couldn't do it myself.")
        lines = windows_claude.hand_lines(ctx.repo_root, seen, now, before=before, **where)
        job.receipt.extend(lines)


def _runs(entry):
    """What somebody else's entry runs, as the end of a sentence."""
    if entry.starts == windows_claude.PROGRAM:
        return "another program"
    return f"the embeddington in {entry.says}"


def _update_time(plan, answers):
    """The nightly time answered; "other" (pick it later) takes the plan's default time."""
    chosen = answers.get(_TIME_ANSWER, "other")
    if chosen != "other":
        return chosen
    question = next((q for q in plan["questions"] if q["id"] == _TIME_ANSWER), None)
    return question["default"] if question else DEFAULT_UPDATE_TIME


# What an answer asks for: the change's kind, its params and the questions it comes from.
_PATH_CHANGE = ("path-entry", {}, ("path_entry",))
_DESKTOP_CHANGE = ("desktop-config", {}, ("claude_desktop",))
_WINDOWS_DESKTOP_CHANGE = ("desktop-config", {}, (_WINDOWS_DESKTOP,))


def _schedule_change(ctx, plan, answers, run, job):
    """The change to the nightly update that the answers ask a person for, or None.

    As `_PATH_CHANGE`. The schedule is only read.
    """
    updates = answers.get("updates")
    if updates == "on":
        if schedule.on_old_cron(run, **ctx.schedule_where):
            return None  # it stays there: `_on_old_cron`
        return "schedule-install", {"time": _update_time(plan, answers)}, _NIGHTLY_ANSWERS
    if updates == "off" and "updates" in job.given:
        # Only when said by name: a defaulted "off" leaves the schedule as it is, and is no "no".
        # What can't be read may still run the update: don't call it off.
        where = ctx.schedule_where
        if schedule.unknown(run, **where) or schedule.present(run, **where):
            return "schedule-remove", {}, ("updates",)
    return None


def _on_old_cron(ctx, time, named, run, job):
    """``updates=on`` on a Mac or WSL2 whose crontab has our line: it stays there, on cron.

    Moving it to launchd or to Windows is a change of its own, which the updates offer. A time
    given by name is set at once, as `settings set updates.time` does.
    """
    if "updates" in job.given:  # as approving it would: an old no ends
        settings.remember(ctx, "updates.enabled", "on")
    where = ctx.schedule_where
    if not named or {schedule.line_time(run), schedule.installed_time(run, **where)} == {time}:
        job.in_place("schedule-install")
    else:
        told = []
        try:
            schedule.set_time(run, ctx.repo_root, time, which=ctx.which, tell=told.append, **where)
        except SetupError as err:
            job.schedule_stuck(err)
            return
        job.receipt.append(f"Nightly updates: on, now at {time}.")
        job.receipt.extend(told)
    if ctx.platform == "wsl2":
        said = "Nightly updates: your crontab still runs them."
        turned_down = declined.stands(ctx.state_dir(), "schedule-move", {})
        if not turned_down and schedule.can_move(run, env=ctx.env):
            said += " Windows can do it better, and the next update offers to move them."
        job.receipt.append(said)
    if named:
        settings.remember(ctx, "updates.time", time)


def _after_the_run(ctx, plan, answers, steps, run, job):
    """After a run that finished: Claude, then the preview-first changes the answers ask for.

    ``updates=on`` proposes the schedule, except where an old crontab line runs (`_on_old_cron`);
    ``updates=off`` given by name is saved, or, with a nightly update scheduled, proposes
    removing it (the schedule is only read). A ``path_entry=no`` given by name is kept too, so
    that no update asks either again (#246).
    """
    _claude_code_line(answers, job)
    _desktop(ctx, answers, steps, run, job)
    _claude_on_windows(ctx, answers, steps, run, job)
    updates = answers.get("updates")
    change = _schedule_change(ctx, plan, answers, run, job)
    if updates == "on":
        time = _update_time(plan, answers)
        named = _TIME_ANSWER in job.given and answers[_TIME_ANSWER] != "other"
        if change is None:
            _on_old_cron(ctx, time, named, run, job)
        else:
            if named:
                # Saved at once, as `settings set updates.time` does, so that a later run that
                # proposes the schedule again asks for this time and not for an older one.
                settings.remember(ctx, "updates.time", time)
            kind, params, answered = change
            why = "Keep embeddington up to date every night."
            job.propose(kind, params, why, answered=answered)
    elif updates == "off" and "updates" in job.given:
        if change is not None:
            kind, params, answered = change
            why = "Stop the nightly update, as the install answers asked."
            job.propose(kind, params, why, answered=answered)
        else:
            settings.remember(ctx, "updates.enabled", "off")
            job.receipt.append(
                "Nightly updates: off, as you chose. To turn them on: "
                "embeddington settings set updates.enabled on"
            )
    path_entry = answers.get("path_entry")
    if path_entry == "yes":
        kind, params, answered = _PATH_CHANGE
        why = "Put the embeddington command on your PATH."
        job.propose(kind, params, why, answered=answered)
    elif path_entry == "no" and "path_entry" in job.given:
        declined.said_no(ctx.state_dir(), "path-entry", {})


def _status(ctx, steps, run, job):
    """The ``status --json`` document after the run, or None when it couldn't be read."""
    from installer import status

    try:
        return status.collect_status(
            steps,
            run=run,
            repo_root=ctx.repo_root,
            env=ctx.env,
            home=ctx.home,
            platform=ctx.platform,
        )
    except SetupError as err:
        job.error(err)
        return None


def apply_install(ctx, plan, answers, *, deps=None, on_step=None, kept=False):
    """Carry out a set of answers: just-do-it work runs, the rest waits for a person.

    The wizard runs unattended (``embeddington-setup --yes``): ``--update`` for
    ``mode=update``, ``--repair`` for ``mode=repair``, the install flow for a machine
    without an install. Its own unattended proposals are silenced, so every proposal comes
    from an answer:

    - ``runtime``: ``use`` runs; ``install:<name>`` proposes ``runtime-install`` and stops;
      ``install:colima`` shows the installer's manual steps and stops, proposing nothing;
      ``other`` stops with one sentence. Stopping runs nothing else. A defaulted
      ``install:<name>`` a person said no to before stops as failed (exit 1), unproposed.
    - ``claude_code``: ``yes`` connects Claude Code (just-do-it); ``no`` doesn't connect
      it (an update still repoints a registration that already exists, as every update
      does).
    - ``claude_desktop``: ``extension`` opens Claude Desktop's install window after the
      server passes its check, without waiting (a defaulted one skips a Desktop already
      wired, said no to, or set to run another folder's server); ``config`` proposes
      ``desktop-config``.
    - ``windows_claude_code`` and ``windows_claude_desktop`` act only when they were given, after
      the server's check: ``yes`` connects Claude Code on Windows (just-do-it), ``replace:…``
      does so in place of the entry that the question named, and ``config`` proposes
      ``desktop-config``. Without an answer the receipt says how to connect it. An update and a
      repair still put our own entry in Claude Code right, and name an old one in Claude Desktop.
    - ``updates=on`` proposes ``schedule-install`` at ``updates_time`` (one given by name
      is saved as ``updates.time``). A Mac whose crontab has our line keeps it, and a time
      given by name is set there at once. ``updates=off`` given by name proposes
      ``schedule-remove`` when a nightly update is scheduled; ``path_entry=yes`` proposes
      ``path-entry``.

    Claude and the preview-first proposals follow only a run that finished. A run that
    finished with failed releases (an install, repair or update; the wizard exits 1 for
    those) counts as finished: its receipt names each failed release with its card, the
    steps after it still run, and it exits 1. A run that stopped on an error proposes
    nothing. Nothing is moved or cloned: a given ``install_dir`` must be this clone.
    Nothing preview-first is approved or applied here.

    Args:
        ctx: The EngineContext; its console gets the wizard's output.
        plan: The plan from `build_install_plan`.
        answers: From `parse_answers` (a plain dict counts every answer as given).
        deps: The wizard's step functions (default: the production ones, journaled).
            Tests inject stubs here.
        on_step: Optional callable(step, state, detail) told as each wizard step starts
            and ends (see `installer.engine.progress`); passed to ``cli.main``.
        kept: The answers were kept from when the run was started, maybe by another shell,
            which may have asked other questions: the receipt names those that had no answer.

    Returns:
        The ``install-result`` document: ``schema``, ``kind``, ``ok``, ``exit_code`` (0
        done, 3 waiting for a person, 1 failed), ``receipt`` (plain lines), ``pending``
        (``{id, title}`` of each change left waiting), ``errors`` (the cards this run
        raised), ``warnings`` (cards that don't make it a failed run) and ``status`` (the
        ``status --json`` document afterwards).

    Raises:
        SetupError: EMB-73 when a given ``install_dir`` isn't this clone; nothing has run.
    """
    given = getattr(answers, "given", frozenset(answers))
    check_folder(ctx, answers, given)
    job = _Job(ctx, given)
    _say_left_out(job, getattr(answers, "left_out", None))
    if kept:
        _say_defaults(job, answers)
    mode = answers.get("mode")
    argv = {"update": ["--update", "--yes"], "repair": ["--repair", "--yes"]}.get(mode, ["--yes"])
    steps, run, log = _wizard_steps(ctx, argv, deps)
    try:
        if not _runtime_holds(job, answers.get("runtime", "use")):
            inner = _for_this_run(ctx, plan, answers, steps, run, job)
            if _run_wizard(ctx, job, argv, inner, mode, log, on_step):
                _after_the_run(ctx, plan, answers, inner, run, job)
            if job.new_qdrant_key:  # also when a later step stopped the run: Qdrant asks for it
                from installer import stack

                job.receipt.append(stack.KEY_NOTE)
                steps["key_note_told"]()
        status_doc = _status(ctx, steps, run, job)
    finally:
        _close(log)
    failed = job.failed or bool(job.errors)
    if failed:
        code = jsonout.EXIT_FAILED
    elif job.pending or job.held:
        code = jsonout.EXIT_WAITING
    else:
        code = jsonout.EXIT_OK
    return {
        "schema": SCHEMA,
        "kind": "install-result",
        "ok": not failed,
        "exit_code": code,
        "receipt": job.receipt,
        "pending": job.pending,
        "errors": job.errors,
        "warnings": job.warnings,
        "status": status_doc,
    }
