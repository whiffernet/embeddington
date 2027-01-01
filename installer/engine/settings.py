"""Settings: a registry of named settings, and the small ``settings.toml`` that stores yours.

Every setting has a key (``table.name``), a plain-words label, a change level and a source.
The source says where the value on show came from: ``default`` (nothing chose it),
``detected`` (read from this machine, with the evidence) or ``you`` (set by a person or by
Claude Code at a person's request, and stored in ``settings.toml``).

``settings.toml`` lives in the state directory, is mode 0600 and holds only the values
that were set, as strings, under ``schema = 1``. It never holds a secret: secrets stay in
``consumer/.env``, and nothing detected is ever written back. It is written by a small
writer here and read with the stdlib ``tomllib``. A file this module cannot read is an
EMB-71 error for the settings verbs, naming the file and the line; callers that must keep
working anyway (status, update, the nightly job) use `load_or_defaults`, which never
raises and never rewrites the file.

Heavy imports (the stack and cron modules) stay inside functions so plan mode runs with
only ``rich`` installed.
"""

import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

from installer.engine import pending, reading
from installer.engine.context import EngineContext
from installer.engine.files import write_private
from installer.engine.levels import Level, Route, actor, route
from installer.errors import SetupError

SETTINGS_NAME = "settings.toml"
SETTINGS_SCHEMA = 1
SOURCES = ("default", "detected", "you")
THEMES = ("lane-oil", "synthwave", "pastel-pop", "phosphor", "high-contrast")
DEFAULT_PORTS = "6333,6334,8529,8100"

_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")
_CAP = re.compile(r"(\d+)([MG])", re.IGNORECASE)


@dataclass(frozen=True)
class SettingSpec:
    """One setting: what it is, how it is chosen, and how a change to it is made.

    Attributes:
        key: ``table.name``, for example ``ui.theme``.
        label: The user-facing words for it.
        level: How much confirmation a change needs.
        changeable: False when the setting can only be read in this stage.
        default: Callable(ctx) -> the value when nothing else says.
        detect: Callable(ctx) -> ``(value, evidence)`` read from this machine, or None.
        validate: Callable(raw) -> the normalized value; raises ``ValueError(reason)``.
        change_kind: The preview-first change that applies a new value: its kind, or a
            callable(value) -> kind when the value picks the kind. None for just-do-it
            and read-only settings.
        help: One line of plain help.
        change_params: Callable(ctx, value) -> the params the proposal carries, for a
            setting whose change needs more than the value. None means ``{"value": v}``.
    """

    key: str
    label: str
    level: Level
    changeable: bool
    default: Callable[[EngineContext], str]
    detect: Callable[[EngineContext], tuple[str, str] | None]
    validate: Callable[[str], str]
    change_kind: str | Callable[[str], str] | None
    help: str
    change_params: Callable[[EngineContext, str], dict[str, str]] | None = None


@dataclass(frozen=True)
class SettingView:
    """A setting as shown to a person: its value and where the value came from.

    Attributes:
        key: The setting's key.
        label: The user-facing words.
        value: The value on show.
        source: "default", "detected" or "you"; "unknown", as the value then is too, when
            what holds it didn't answer in time.
        evidence: What a detected value was read from, or a note; else None.
        level: The change level.
        changeable: False when read-only.
        help: One line of plain help.
    """

    key: str
    label: str
    value: str
    source: str
    evidence: str | None
    level: Level
    changeable: bool
    help: str


@dataclass(frozen=True)
class SetOutcome:
    """What `set_value` did.

    Attributes:
        key: The setting.
        value: The validated value.
        route: APPLY (done), CONFIRM (approved on this terminal) or QUEUE (waiting in
            Pending for a person).
        proposal_id: The Pending id when a change was proposed, else None.
        note: What the person should know beside it, or "".
    """

    key: str
    value: str
    route: Route
    proposal_id: str | None
    note: str = ""


# ---- validation -------------------------------------------------------------------


def _one_of(choices):
    def validate(raw):
        value = raw.strip().lower()
        if value not in choices:
            raise ValueError(f"must be one of: {', '.join(choices)}")
        return value

    return validate


def _validate_time(raw):
    from installer import cron

    return cron.normalize_time(raw)


def _validate_cap(raw):
    match = _CAP.fullmatch(raw.strip())
    if not match:
        raise ValueError("must be a size like 2G")
    number, unit = int(match.group(1)), match.group(2).upper()
    if (unit == "G" and number < 1) or (unit == "M" and number < 1024):
        raise ValueError("must be at least 1G")
    return f"{number}{unit}"


# ---- defaults and detection -------------------------------------------------------


def _scheduler(ctx):
    from installer import schedule

    return schedule.scheduler(ctx.run, platform=ctx.platform, home=ctx.home, env=ctx.env)


def _installed_time(ctx):
    from installer import schedule

    return schedule.installed_time(ctx.run, platform=ctx.platform, home=ctx.home, env=ctx.env)


def _detect_updates_enabled(ctx):
    name = _scheduler(ctx)
    if name == "launchd":
        return "on", "a launchd agent runs it"
    if name == "cron":
        return "on", "an embeddington line is in your crontab"
    if name == "task-scheduler":
        return "on", "a task in Windows' Task Scheduler runs it"
    return None


def _detect_updates_time(ctx):
    found = _installed_time(ctx)
    if not found:
        return None
    where = {
        "launchd": "the launchd agent",
        "task-scheduler": "the task in Windows' Task Scheduler",
    }.get(_scheduler(ctx), "your crontab")
    return found, f"read from {where}"


def nightly_unread(ctx):
    """What couldn't be read on WSL2, so that nobody takes the nightly update for off.

    Args:
        ctx: The EngineContext.

    Returns:
        `schedule.unknown`'s words, or "". Always "" on a Mac, whose unreadable crontab is rarely
        more than an administrator's rule and has sentences of its own.
    """
    from installer import schedule

    if ctx.platform != "wsl2":
        return ""
    return schedule.unknown(ctx.run, platform=ctx.platform, home=ctx.home, env=ctx.env)


def _env_file(ctx):
    return Path(ctx.repo_root) / "consumer" / ".env"


def _detect_memory_cap(ctx):
    from consumer import env_file

    value = env_file.read_key(_env_file(ctx), "ARANGO_MEMORY_CAP")
    return (value, "ARANGO_MEMORY_CAP in consumer/.env") if value else None


def _default_memory_cap(ctx):
    from installer import stack

    return stack.adaptive_memory_cap(stack.container_memory_bytes(ctx.run))


def _detect_network_access(ctx):
    from installer import network_access

    value = network_access.setting(_env_file(ctx))
    return (value, f"{network_access.BIND_KEY} in consumer/.env") if value else None


def _detect_state_dir(ctx):
    if ctx.env.get("EMBEDDINGTON_HOME"):
        why = "set by EMBEDDINGTON_HOME"
    elif ctx.env.get("XDG_DATA_HOME"):
        why = "set by XDG_DATA_HOME"
    else:
        why = "the default location"
    return str(ctx.state_dir()), why


def _detect_runtime(ctx):
    """The best container runtime: the top supported one that answered, ranked."""
    from installer.docker_probe import find_runtimes, rank_runtimes

    for rt in rank_runtimes(find_runtimes(ctx)):
        if rt.supported and rt.answering:
            return rt.name, f"{rt.context or 'default'}, answered in {rt.answer_ms} ms"
    return None


def _no_detect(_ctx):
    return None


def _schedule_kind(value):
    return "schedule-install" if value == "on" else "schedule-remove"


def _schedule_params(ctx, value):
    """Params for the schedule proposal: the time to install at, or none to remove.

    A schedule that already exists keeps its own time (what is installed is the truth); with
    none, the time saved with ``updates.time`` is used, then the time of an install that is
    already waiting (someone asked for it by name), then the default.
    """
    if value != "on":
        return {}
    installed = _installed_time(ctx)
    if installed:
        return {"time": installed}
    waiting = [p for p in pending.list_proposals(ctx) if p.kind == _schedule_kind("on")]
    saved = load_or_defaults(ctx)[0].get("updates.time")
    for time in (saved, waiting[-1].params.get("time") if waiting else None):
        try:
            return {"time": _validate_time(time)}
        except (ValueError, AttributeError):
            continue
    return {"time": _default_updates_time(ctx)}


def schedule_install_params(ctx):
    """Params for proposing the nightly schedule: the installed time, else the saved one,
    else that of an install already waiting, else 06:00.

    Args:
        ctx: The EngineContext.

    Returns:
        ``{"time": "HH:MM"}``.
    """
    return _schedule_params(ctx, "on")


def _default_updates_time(_ctx):
    return "06:00"


def _apply_updates_time(ctx, value):
    """Rewrite the time of the schedule that is there, at once; with none, do nothing.

    Returns:
        What may keep its old time, because it couldn't be reached (`schedule.set_time`), or "".

    Raises:
        SetupError: EMB-62 when the crontab, a Mac's agent or the task in Windows couldn't be
            read or rewritten.
    """
    from installer import schedule

    told = []
    schedule.set_time(
        ctx.run,
        ctx.repo_root,
        value,
        which=ctx.which,
        platform=ctx.platform,
        env=ctx.env,
        home=ctx.home,
        tell=told.append,
    )
    if told:
        return told[0]
    unread = schedule.unknown(ctx.run, platform=ctx.platform, home=ctx.home, env=ctx.env)
    return schedule.LINE_MAY_RUN if schedule.place("cron") in unread else ""


def _spec(
    key, label, level, changeable, default, detect, validate, change_kind, help, change_params=None
):
    return SettingSpec(
        key, label, level, changeable, default, detect, validate, change_kind, help, change_params
    )


def _read_only(raw):
    raise ValueError("read-only")


_SPECS = (
    _spec(
        "ui.theme",
        "Colour theme",
        Level.JUST_DO_IT,
        True,
        lambda ctx: "lane-oil",
        _no_detect,
        _one_of(THEMES),
        None,
        f"How the app looks: {', '.join(THEMES)}.",
    ),
    _spec(
        "updates.enabled",
        "Nightly updates",
        Level.PREVIEW_FIRST,
        True,
        lambda ctx: "off",
        _detect_updates_enabled,
        _one_of(("on", "off")),
        _schedule_kind,
        "Whether your computer updates embeddington every night (on or off).",
        _schedule_params,
    ),
    _spec(
        "updates.time",
        "Update time",
        Level.JUST_DO_IT,
        True,
        _default_updates_time,
        _detect_updates_time,
        _validate_time,
        None,
        "When the nightly update runs, as a 24-hour time like 06:00.",
    ),
    _spec(
        "stack.arango_memory_cap",
        "Graph database memory limit",
        Level.PREVIEW_FIRST,
        True,
        _default_memory_cap,
        _detect_memory_cap,
        _validate_cap,
        "memory-cap",
        "How much memory the graph database may use, like 2G (at least 1G).",
    ),
    _spec(
        "stack.network_access",
        "Let other computers connect",
        Level.PREVIEW_FIRST,
        True,
        lambda ctx: "off",
        _detect_network_access,
        _one_of(("on", "off")),
        "network-access",
        "Whether other computers on your network can connect to your databases (on or off).",
    ),
    _spec(
        "install.path",
        "Install folder",
        Level.PREVIEW_FIRST,
        False,
        lambda ctx: str(ctx.repo_root),
        _no_detect,
        _read_only,
        None,
        "Where embeddington is installed. Read-only here.",
    ),
    _spec(
        "state.dir",
        "Data folder",
        Level.PREVIEW_FIRST,
        False,
        lambda ctx: str(ctx.state_dir()),
        _detect_state_dir,
        _read_only,
        None,
        "Where embeddington keeps its own files. Read-only here.",
    ),
    _spec(
        "runtime.active",
        "Container app",
        Level.PREVIEW_FIRST,
        False,
        lambda ctx: "unknown",
        _detect_runtime,
        _read_only,
        None,
        "The container app embeddington runs on. Read-only here.",
    ),
    _spec(
        "stack.ports",
        "Ports",
        Level.PREVIEW_FIRST,
        False,
        lambda ctx: DEFAULT_PORTS,
        _no_detect,
        _read_only,
        None,
        "The local ports the stack uses. Read-only here.",
    ),
)

# key -> spec, in display order. Tests add and remove entries with monkeypatch.setitem.
SETTINGS: dict[str, SettingSpec] = {spec.key: spec for spec in _SPECS}

# key -> callable(ctx, value) run before a just-do-it value is saved. A key with none is
# just saved. ``updates.time`` rewrites the time of an existing schedule.
APPLIERS: dict[str, Callable[[EngineContext, str], object]] = {"updates.time": _apply_updates_time}

# Settings whose live value is read from the schedule: it outranks anything saved.
_SCHEDULE_TRUTH = ("updates.enabled", "updates.time")


# Settings whose live value is the line in consumer/.env: a saved value that no longer
# matches it must never hide that the ports are open.
_ENV_TRUTH = ("stack.network_access",)


# ---- the file ---------------------------------------------------------------------


def _path(ctx):
    return Path(ctx.state_dir()) / SETTINGS_NAME


def _unreadable(path, reason, fix):
    return SetupError("EMB-71", f"Your settings file {path} couldn't be read: {reason}", fix)


def load(ctx):
    """Read ``settings.toml`` strictly into a flat ``{"table.key": value}`` dict.

    Args:
        ctx: The EngineContext.

    Returns:
        The stored values (empty when the file does not exist). Strings, ints and bools
        come back as they are; anything else is kept so `save` can refuse it.

    Raises:
        SetupError: EMB-71 when the file can't be opened or isn't valid TOML; the message
            names the file and, for a syntax error, the line.
    """
    path = _path(ctx)
    try:
        text = path.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise _unreadable(
            path,
            f"{type(exc).__name__}.",
            f"Move {path} aside and embeddington uses its defaults.",
        ) from exc
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise _unreadable(
            path,
            f"{exc}.",
            f"Fix that line in {path}, or move the file aside and embeddington uses its defaults.",
        ) from exc
    flat = {}
    for name, value in data.items():
        if name == "schema":
            continue
        if isinstance(value, dict):
            for sub, inner in value.items():
                flat[f"{name}.{sub}"] = inner
        else:
            flat[name] = value
    return flat


def load_or_defaults(ctx):
    """Read the settings without ever failing: a bad file reads as no settings.

    For callers that must keep working on a hand-edited or corrupt file (status, update,
    the nightly job). It never writes the file.

    Args:
        ctx: The EngineContext.

    Returns:
        ``(values, warning)``: the stored values, or ``({}, text)`` where the text says
        why the file was ignored.
    """
    try:
        return load(ctx), None
    except SetupError as err:
        return {}, f"{err.friendly} Using defaults."
    except Exception as exc:  # noqa: BLE001 - this function's contract is to never raise
        return {}, f"Settings were ignored ({type(exc).__name__}). Using defaults."


def chosen(state_dir, key):
    """The value a person saved for one setting, for callers with no EngineContext.

    Args:
        state_dir: The install's state directory.
        key: The setting's key.

    Returns:
        The saved value when it is allowed, or None (nobody chose, or the file can't be
        read).
    """
    where = SimpleNamespace(state_dir=lambda: state_dir)
    return _stored_valid(SETTINGS[key], load_or_defaults(where)[0])


def _key(name):
    return name if _BARE_KEY.fullmatch(name) else _string(name)


def _string(text):
    out = ['"']
    for ch in text:
        if ch in '"\\':
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _scalar(path, key, value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return _string(value)
    raise _unreadable(
        path,
        f"{key} holds a value this version can't keep ({type(value).__name__}).",
        f"Edit or remove {key} in {path}, then try again.",
    )


def save(ctx, values):
    """Write the settings atomically as ``settings.toml`` (mode 0600).

    The file is ``schema = 1``, then bare keys, then one ``[table]`` per key prefix, with
    keys sorted. Unknown keys read from an earlier file are kept as long as they are
    strings, ints or bools.

    Args:
        ctx: The EngineContext.
        values: Flat ``{"table.key": value}`` to store.

    Returns:
        The path written.

    Raises:
        SetupError: EMB-71 when a value is not a string, int or bool (the file is left
            as it was).
    """
    path = _path(ctx)
    top, tables = [], {}
    for name in sorted(values):
        table, dot, sub = name.partition(".")
        line = f"{_key(sub if dot else table)} = {_scalar(path, name, values[name])}"
        if dot:
            tables.setdefault(table, []).append(line)
        else:
            top.append(line)
    out = [f"schema = {SETTINGS_SCHEMA}", *top]
    for table in sorted(tables):
        out += ["", f"[{_key(table)}]", *tables[table]]
    write_private(path, "\n".join(out) + "\n")
    return path


def remember(ctx, key, value):
    """Save one value a person has already chosen, without ever failing.

    For a choice that is already carried out (an approved change, the wizard's yes): a
    settings file that can't be read or written must not turn that into an error, so it is
    left as it is.

    Args:
        ctx: The EngineContext.
        key: The setting's key.
        value: The value, already validated.
    """
    try:
        stored = load(ctx)
        if stored.get(key) != value:
            save(ctx, {**stored, key: value})
    except (SetupError, OSError):
        pass


def nightly_turned_off(ctx):
    """Whether a person turned the nightly update off, so that no run brings it up again.

    The saved ``updates.enabled`` says so. When nothing is saved there (an approval made
    before approvals were saved, or a settings file that can't be read), the last schedule
    change that was applied does.

    Args:
        ctx: The EngineContext.

    Returns:
        True when it was turned off. False when it was turned on or nobody ever chose.
    """
    chosen = _stored_valid(SETTINGS["updates.enabled"], load_or_defaults(ctx)[0])
    if chosen is not None:
        return chosen == "off"
    applied = [
        p
        for p in pending.list_proposals(ctx, include_resolved=True)
        if p.status == "applied" and p.kind in (_schedule_kind("on"), _schedule_kind("off"))
    ]
    last = max(applied, key=lambda p: p.resolved_at or "", default=None)
    return last is not None and last.kind == _schedule_kind("off")


# ---- views and changes ------------------------------------------------------------


def _stored_valid(spec, stored):
    """The saved value for ``spec`` when it is present and allowed, else None."""
    raw = stored.get(spec.key)
    try:
        return spec.validate(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def _view_from_schedule(ctx, spec, stored):
    """View of a schedule-truth setting: the live schedule wins over what is saved."""
    saved = _stored_valid(spec, stored) if spec.changeable else None
    found = spec.detect(ctx)
    if found:
        evidence = found[1]
        if saved is not None and saved != found[0]:
            evidence += f"; settings.toml says {saved}"
        return _make_view(spec, found[0], "detected", evidence)
    if unread := nightly_unread(ctx):
        return _make_view(spec, "unknown", "unknown", f"{unread} couldn't be read")
    if spec.key == "updates.enabled":
        # No schedule means off, whatever was saved; a saved "on" is out of date.
        note = None
        if saved == "on":
            from installer import schedule

            note = (
                f"settings.toml says on, but {schedule.missing(ctx.platform, ctx.run, env=ctx.env)}"
            )
        return _make_view(spec, "off", "default", note)
    if saved is not None:
        return _make_view(spec, saved, "you", None)
    return None


def _view_from_env(ctx, spec, stored):
    """View of a setting whose truth is consumer/.env; it is "you" when you chose what is there."""
    value, evidence = spec.detect(ctx) or (spec.default(ctx), None)
    if _stored_valid(spec, stored) == value:
        return _make_view(spec, value, "you", None)
    return _make_view(spec, value, "detected" if evidence else "default", evidence)


def _view_one(ctx, spec, stored):
    note = None
    if spec.key in _ENV_TRUTH:
        return _view_from_env(ctx, spec, stored)
    if spec.key in _SCHEDULE_TRUTH:
        schedule_view = _view_from_schedule(ctx, spec, stored)
        if schedule_view is not None:
            return schedule_view
    if spec.changeable and spec.key in stored:
        raw = stored[spec.key]
        try:
            if not isinstance(raw, str):
                raise ValueError("not text")
            return _make_view(spec, spec.validate(raw), "you", None)
        except ValueError:
            note = "the value in settings.toml isn't allowed, so it is ignored"
    found = spec.detect(ctx)
    if found:
        return _make_view(spec, found[0], "detected", found[1])
    return _make_view(spec, spec.default(ctx), "default", note)


def _make_view(spec, value, source, evidence):
    return SettingView(
        spec.key, spec.label, value, source, evidence, spec.level, spec.changeable, spec.help
    )


def view(ctx, values=None):
    """List every setting with its value and where the value came from.

    Args:
        ctx: The EngineContext.
        values: Stored values to use instead of reading the file (for callers that
            already have them from `load_or_defaults`).

    Returns:
        A SettingView per registered setting, in registry order. The nightly update's two are
        "unknown" when nothing says whether it is on.

    Raises:
        SetupError: EMB-71 when ``values`` is None and the file can't be read.
    """
    stored = load(ctx) if values is None else values
    late = None
    shown = []
    for spec in SETTINGS.values():
        if late is None or spec.key not in _SCHEDULE_TRUTH:
            try:
                with reading.limited(ctx) as asked:
                    shown.append(_view_one(asked, spec, stored))
                continue
            except SetupError as err:
                if spec.key not in _SCHEDULE_TRUTH:
                    raise
                late = err.friendly
        shown.append(_make_view(spec, "unknown", "unknown", late))
    return shown


def _not_available(friendly):
    return SetupError(
        "EMB-72",
        friendly,
        "See what you can set with embeddington settings.",
        fix_command="embeddington settings",
    )


def set_value(ctx, key, raw):
    """Change one setting, at the level its change needs.

    Just-do-it settings are saved at once (after their applier, if one is registered).
    Preview-first settings are proposed to Pending: on a terminal the person approves them
    right here, otherwise (unattended, ``--yes``, Claude Code) they wait. Nothing is
    written to ``settings.toml`` until the change is in place.

    Args:
        ctx: The EngineContext.
        key: The setting's key.
        raw: The new value as typed.

    Returns:
        A SetOutcome.

    Raises:
        SetupError: EMB-72 for an unknown or read-only key, a value that isn't allowed, or
            a change that isn't available yet; EMB-71 when settings.toml can't be read.
    """
    spec = SETTINGS.get(key)
    if spec is None:
        raise _not_available(f"There's no setting called {key!r}.")
    if not spec.changeable:
        raise _not_available(f"{key} is read-only here.")
    try:
        value = spec.validate(raw)
    except ValueError as exc:
        raise _not_available(f"{key} {exc}.") from exc
    stored = load(ctx)

    def store():
        save(ctx, {**stored, key: value})

    how = route(spec.level, interactive=ctx.interactive, assume_yes=ctx.assume_yes)
    if how is Route.APPLY:
        applier = APPLIERS.get(key)
        note = applier(ctx, value) if applier is not None else None
        store()
        return SetOutcome(key, value, Route.APPLY, None, note or "")
    kind = spec.change_kind(value) if callable(spec.change_kind) else spec.change_kind
    if kind is None or how not in (Route.CONFIRM, Route.QUEUE):
        raise _not_available(f"{key} can't be changed from here.")
    who = actor(ctx.env, interactive=ctx.interactive)
    params = spec.change_params(ctx, value) if spec.change_params else {"value": value}
    proposal = pending.propose(ctx, kind, params, why=f"{who} set {key}")
    if proposal.status == "applied":  # it was already so
        store()
        return SetOutcome(key, value, Route.APPLY, None)
    if how is Route.CONFIRM:
        proposal = pending.approve(ctx, proposal.id)
        if proposal.status == "applied":
            store()
            return SetOutcome(key, value, Route.CONFIRM, proposal.id)
    return SetOutcome(key, value, Route.QUEUE, proposal.id)
