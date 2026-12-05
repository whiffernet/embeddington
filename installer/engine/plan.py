"""The install plan: what this machine looks like, what to ask, and what would happen.

`build_install_plan` is strictly read-only. It senses the machine (the same probes the
findings use), turns the answers a person still has to give into questions with the
recommended option first and the reason and evidence beside every option, and lists the
actions the default answers would lead to, each with its change level. It never creates the
state directory, never writes settings or a journal, and never runs a command that changes
anything. The plan holds findings and questions only: no ``.env`` value is ever read into it.

Plan mode runs on a machine with only ``rich`` installed (the launcher's first step), so
this module and everything it imports at module level stay light.
"""

from dataclasses import asdict, dataclass, field
from pathlib import Path

from installer import cron, path_shim
from installer.docker_probe import find_runtimes, rank_runtimes
from installer.engine import paths, settings
from installer.engine.appliers import RuntimeInstall
from installer.engine.findings import collect_findings, findings_to_json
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
                "re-checks every part and fixes what's broken, which takes longer",
                {},
            ),
        ],
    )


def _checks_evidence(checks):
    return {c.name: f"{c.level}: {c.message}" for c in checks}


def _install_dir_question(ctx, install_dir):
    """Ask where to put the clone, checking the candidate (and a subfolder if it is refused)."""
    shown = str(install_dir) if install_dir else DEFAULT_INSTALL_DIR
    target = Path(install_dir) if install_dir else ctx.home / "embeddington"

    def check(folder):
        return paths.check_install_dir(folder, home=ctx.home, platform=ctx.platform)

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
    if refused and any(c.name == "empty" for c in refused):
        sub = target / "embeddington"
        sub_checks = check(sub)
        options.insert(
            0,
            Option(
                str(sub),
                f"Install into {sub}",
                not any(c.level == "refuse" for c in sub_checks),
                "a new folder inside it, so nothing already there is touched",
                _checks_evidence(sub_checks),
            ),
        )
    if not any(o.recommended for o in options):
        options[0] = Option(**{**asdict(options[0]), "recommended": True})
    return _question("install_dir", "Where should embeddington live?", options)


def _installable(ctx, runtime):
    """True when `RuntimeInstall` could install ``runtime`` on this machine."""
    try:
        RuntimeInstall()._command(ctx, {"runtime": runtime})  # noqa: SLF001 - the shared rule
    except SetupError:
        return False
    return True


def _runtime_question(ctx, runtimes):
    ranked = rank_runtimes(runtimes)
    best = ranked[0] if ranked and ranked[0].supported else None
    options = []
    if best is not None:
        evidence = {"runtime": best.name}
        if best.answer_ms is not None:
            evidence["answered_in"] = f"{best.answer_ms} ms"
        if best.server_version:
            evidence["server"] = best.server_version
        if best.context:
            evidence["context"] = best.context
        if best.answering:
            options.append(
                Option(
                    "use",
                    f"Use {best.name}",
                    True,
                    f"it's running and answered in {best.answer_ms} ms",
                    evidence,
                )
            )
        else:
            options.append(
                Option(
                    "use",
                    f"Use {best.name} (start it first)",
                    False,
                    "it's installed but isn't running right now",
                    evidence,
                )
            )
    have_answer = bool(best and best.answering)
    if _installable(ctx, "orbstack"):
        options.append(
            Option(
                "install:orbstack",
                "Install OrbStack",
                not have_answer,
                "a Mac container runtime this installer can set up for you with Homebrew",
                {"platform": ctx.platform},
            )
        )
    if ctx.platform == "darwin" and ctx.which("brew"):
        options.append(
            Option("install:colima", "Install Colima", False, _COLIMA_REASON, {"via": "brew"})
        )
    if _installable(ctx, "docker-engine"):
        options.append(
            Option(
                "install:docker-engine",
                "Install Docker Engine",
                not have_answer,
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
    """The nightly-update questions; an existing install defaults to what its crontab says."""
    saved = settings.load_or_defaults(ctx)[0].get("updates.time")
    saved = saved if isinstance(saved, str) and saved else None
    default_on, default_time = "on", saved or DEFAULT_UPDATE_TIME
    source, time_source = {}, ""
    if existing:
        installed = cron.installed_time(ctx.run)
        if cron.cron_line_present(ctx.run):
            where = f"your crontab, {installed}" if installed else "your crontab"
        else:
            default_on, where = "off", "your crontab has no embeddington line"
        source = {"source": where}
        default_time = installed or saved or DEFAULT_UPDATE_TIME
        time_source = (
            f"your crontab, {installed}"
            if installed
            else f"your saved settings, {saved}"
            if saved
            else "the usual time"
        )
    on = Option(
        "on", "Yes, every night", True, "keeps your graph fresh without you thinking about it", {}
    )
    off = Option("off", "No, I'll update by hand", False, "nothing runs by itself", {})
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


def _questions(ctx, findings, runtimes, *, launcher, install_dir):
    questions = []
    existing = _existing_install(findings)
    if existing:
        questions.append(_mode_question())
    elif launcher:
        questions.append(_install_dir_question(ctx, install_dir))
    questions.append(_runtime_question(ctx, runtimes))
    if ctx.which("claude"):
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
    questions.extend(_updates_questions(ctx, existing))
    bin_dir = ctx.home / ".local" / "bin"
    shell = Path(ctx.env.get("SHELL", "")).name
    if shell in ("bash", "zsh") and not path_shim.dir_on_path(bin_dir, ctx.env):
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
        answers: ``{question id: answer value}``, as the default answers would be.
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
        actions.append(_action(f"runtime:{name}", f"Install {name}", Level.PREVIEW_FIRST))
    if answers.get("claude_code") == "yes":
        actions.append(_action("claude-code", "Connect Claude Code", Level.JUST_DO_IT))
    if answers.get("claude_desktop") in ("extension", "config"):
        actions.append(_action("desktop-config", "Connect Claude Desktop", Level.PREVIEW_FIRST))
    if answers.get("updates") == "on":
        when = answers.get("updates_time", DEFAULT_UPDATE_TIME)
        actions.append(_action("schedule", f"Update every night at {when}", Level.PREVIEW_FIRST))
    if answers.get("path_entry") == "yes":
        actions.append(_action("path-entry", "Add ~/.local/bin to your PATH", Level.PREVIEW_FIRST))
    return actions


def build_install_plan(ctx, *, launcher, install_dir=None, runtimes=None):
    """Build the read-only install plan.

    Args:
        ctx: The EngineContext.
        launcher: True when the plan is for the launcher (no clone exists yet).
        install_dir: A folder to ask about instead of ``~/embeddington`` (launcher only).
        runtimes: Container runtimes already sensed (default: sensed and ranked here, once).

    Returns:
        The plan document: ``schema``, ``kind`` ("install-plan"), ``findings``,
        ``questions`` (recommended option first), ``actions`` and ``notes``.
    """
    if runtimes is None:
        runtimes = rank_runtimes(find_runtimes(ctx))
    findings = collect_findings(ctx, runtimes=runtimes)
    questions = _questions(ctx, findings, runtimes, launcher=launcher, install_dir=install_dir)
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
