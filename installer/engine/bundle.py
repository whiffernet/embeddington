"""The debug bundle: one Markdown file a person hands to their own Claude.

It collects versions, the machine, settings, status, pending changes, open errors, the
Claude wiring, the run journal and the container logs, and it never holds a secret.
Masking is defence in depth:

1. every secret value found in ``consumer/.env``, ``mcp/.env`` and the environment is
   replaced, longest first, by ``set (length N)``;
2. secret-named keys are masked in ``KEY=value``, ``KEY: value`` and ``"KEY": "value"``
   form, and so is the password in ``scheme://user:pass@host``, whatever the list holds;
3. each section is masked, then the assembled bundle is masked once more.

Some over-masking is accepted. Claude Desktop's config and ``~/.claude.json`` are never
read: they can hold other MCP servers' passwords.
"""

import json
import platform as platform_module
import re
import subprocess
import urllib.parse
from dataclasses import asdict
from datetime import timezone
from pathlib import Path

from installer import mcp_clients, mcp_env, runlog, update_record
from installer.engine import cards, display, files, pending, settings
from installer.engine.findings import collect_findings, findings_to_json
from installer.errors import SetupError

SECRET_KEY = re.compile(r"(PASSWORD|PASSWD|TOKEN|SECRET|API_KEY|APIKEY|CREDENTIAL|_KEY$)", re.I)

SERVICES = ("qdrant", "arango", "embed")
DEFAULT_LOG_LINES = 100
MAX_LOG_LINES = 1000
BUNDLE_LOG_LINES = 50
JOURNAL_LINES = 200
ERROR_CARDS = 20
MIN_SECRET_LENGTH = 4
COMMAND_TIMEOUT = 30
CLIPBOARD_TIMEOUT = 5

EXTRA_SECRET_KEY = re.compile(r"(API[-_]?KEY|_PASS$|AUTHORIZATION)", re.I)

_MASKED = r"set \(length \d+\)"
_MASKED_RE = re.compile(_MASKED)
# A secret-named key, its separator and, for a quoted value, the opening quote. Only the
# key is matched, never the value, so a non-secret key's text is scanned like any other.
_KEY_AT = re.compile(
    r"""(?<![A-Za-z0-9_.-])(?P<key>[A-Za-z0-9_.-]+)(?P<close>(?:\\?["'])?)"""
    r"""(?P<sep>[ \t]*[=:][ \t]*)(?P<open>(?:\\?["'])?)"""
)
_FLAG = re.compile(
    r"(?<![\w-])(?P<key>--[A-Za-z0-9_.-]+)(?P<gap>[ \t]+)(?!set \(length )(?P<val>\S+)"
)
_BEARER = re.compile(r"(?P<head>\bBearer\s+)(?P<val>[A-Za-z0-9._~+/=-]{4,})", re.I)
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=(.*)$")
_NON_SPACE = re.compile(r"\S*")
# Under a secret-named key only these are not secrets: a literal, or the start/end of a
# container. Numbers are masked. A literal followed by more text only counts in JSON
# text (a quoted key), where `null,` ends the value.
_PLAIN_LEAD = re.compile(r"(?:null|none|true|false)\s*[,}\]]", re.I)
_PLAIN_VALUE = re.compile(r"(?:null|none|true|false|[{\[]\]?}?)", re.I)


def _label(length):
    return f"set (length {length})"


def _is_secret_key(key):
    return bool(SECRET_KEY.search(key) or EXTRA_SECRET_KEY.search(key))


def _unquote(value):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _userinfo_span(run):
    """Locate the secret in the text after ``scheme://``: ``(start, end)`` or None.

    The userinfo ends at the last ``@``. With a colon before any slash, the secret is the
    password after the first colon (the user stays); with no colon and no slash, the whole
    userinfo is the secret (``https://TOKEN@host``).
    """
    at = run.rfind("@")
    if at <= 0:
        return None
    colon, slash = run.find(":"), run.find("/")
    if 0 <= colon < at and (slash < 0 or colon < slash):
        return colon + 1, at
    if slash < 0 or slash > at:
        return 0, at
    return None


def _url_secret_spans(text):
    """Yield ``(start, end)`` of the userinfo secret after each ``://`` in ``text``.

    The scheme is not matched, so a URL glued to other characters is still found. Each
    run of non-space text after ``://`` is looked at once, so the scan is linear.
    """
    i = 0
    while True:
        i = text.find("://", i)
        if i < 0:
            return
        start = i + 3
        end = _NON_SPACE.match(text, start).end()
        span = _userinfo_span(text[start:end])
        if span is not None and span[0] < span[1]:
            yield start + span[0], start + span[1]
        i = max(end, start)


def _userinfo_secrets(value):
    """Return the URL userinfo secrets in ``value``, raw and percent-decoded."""
    found = []
    for start, end in _url_secret_spans(value):
        raw = value[start:end]
        found.extend([raw, urllib.parse.unquote(raw)])
    return found


def _env_values(raw):
    """Every form a dotenv value might be echoed in: as written, quoted-out, comment cut."""
    forms = {raw, _unquote(raw)}
    quoted = re.match(r"""(["'])(.*?)\1""", raw)
    if quoted:
        forms.add(quoted.group(2))
    else:
        forms.add(re.split(r"\s+#", raw, maxsplit=1)[0].strip())
    return forms


def _pairs_from_env_file(path):
    """Yield ``(key, value)`` for each assignment in a dotenv file; unreadable gives none."""
    try:
        lines = Path(path).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return
    for line in lines:
        hit = _ENV_LINE.match(line)
        if hit and not line.lstrip().startswith("#"):
            for form in _env_values(hit.group(2).strip()):
                yield hit.group(1), form


def secret_values(ctx):
    """Collect the secret values this machine holds, longest first.

    Sources are ``consumer/.env``, ``mcp/.env`` and ``ctx.env``: the value of every
    secret-named key (a dotenv value both as written and with its quotes or trailing
    ``# comment`` removed), plus the secret part of any ``scheme://user:pass@`` URL found
    in any value there, as written and percent-decoded.

    Args:
        ctx: The EngineContext.

    Returns:
        Distinct values of at least 4 characters, longest first.
    """
    pairs = []
    for rel in ("consumer/.env", "mcp/.env"):
        pairs.extend(_pairs_from_env_file(ctx.repo_root / rel))
    pairs.extend((str(k), str(v)) for k, v in ctx.env.items())
    values = set()
    for key, value in pairs:
        if _is_secret_key(key):
            values.add(value)
        values.update(_userinfo_secrets(value))
    kept = [v for v in values if len(v) >= MIN_SECRET_LENGTH]
    return sorted(kept, key=lambda v: (-len(v), v))


def _spellings(secret):
    """The value as written and as JSON would spell it (escaped, ASCII or not)."""
    return {secret, json.dumps(secret)[1:-1], json.dumps(secret, ensure_ascii=False)[1:-1]}


def _quoted_end(text, start, opener):
    """Index where the quoted value starting at ``start`` ends: its closing quote on this
    line, else the end of the line."""
    line_end = text.find("\n", start)
    line_end = len(text) if line_end < 0 else line_end
    i = start
    while True:
        i = text.find(opener, i, line_end)
        if i < 0:
            return line_end
        if opener != '"' or text[i - 1] != "\\" or i == start:
            return i
        i += 1


def _mask_keyed(text):
    """Mask the value of every secret-named key, wherever the key appears in the text."""
    out, pos, scan = [], 0, 0
    while True:
        hit = _KEY_AT.search(text, scan)
        if hit is None:
            break
        scan = hit.end()
        if not _is_secret_key(hit.group("key")):
            continue
        start, opener = hit.end(), hit.group("open")
        if _MASKED_RE.match(text, start):
            continue
        if opener:
            end = _quoted_end(text, start, opener)
            value = text[start:end]
        elif "=" in hit.group("sep"):
            end = _NON_SPACE.match(text, start).end()
            value = text[start:end]
        else:
            line_end = text.find("\n", start)
            end = len(text) if line_end < 0 else line_end
            value = text[start:end].rstrip()
            end = start + len(value)
            if _PLAIN_VALUE.fullmatch(value.rstrip(",")):
                continue
            if hit.group("close") and _PLAIN_LEAD.match(value):
                continue
        if not value or re.fullmatch(_MASKED, value):
            continue
        out.append(text[pos:start] + _label(len(value)))
        pos = scan = end
    return "".join(out) + text[pos:]


def _mask_urls(text):
    """Mask the userinfo secret after every ``://`` (the user part stays)."""
    out, pos = [], 0
    for start, end in _url_secret_spans(text):
        if _MASKED_RE.fullmatch(text, start, end):
            continue
        out.append(text[pos:start] + _label(end - start))
        pos = end
    return "".join(out) + text[pos:]


def _replace_known(text, secrets):
    """Replace each known value, longest first, in each of its JSON spellings.

    An all-digit value is matched only as a whole number (not inside a longer number or
    word, not before a decimal part), so a secret ``12000`` leaves ``120001`` alone.
    """
    forms = {form: len(secret) for secret in secrets if secret for form in _spellings(secret)}
    for form in sorted(forms, key=len, reverse=True):
        if not form:
            continue
        if form.isdigit():
            text = re.sub(rf"(?<![\w.]){form}(?!\d|\.\d)", _label(forms[form]), text)
        else:
            text = text.replace(form, _label(forms[form]))
    return text


def mask(text, secrets):
    """Replace secret values in ``text`` with ``set (length N)``.

    The structure is masked first, regardless of the list, so a known value inside a longer
    secret-named value can't hide the rest of it:

    - the value of any secret-named key (``SECRET_KEY`` plus ``EXTRA_SECRET_KEY``) in
      ``KEY=value`` (to the next whitespace), ``KEY: value`` (to the end of the line) and
      quoted forms, wherever the key sits, inside a longer string included;
    - ``--flag value`` for secret-named flags;
    - the secret in ``scheme://user:pass@`` (the user stays) and ``scheme://TOKEN@``;
    - ``Bearer`` tokens.

    Then each known value goes, longest first and in each of its JSON spellings, so a
    value that contains a shorter one leaves no tail.

    Over-masking is accepted. ``null``, booleans and empty containers under a secret key
    are left alone; numbers there are masked. Masking masked text changes nothing.

    Args:
        text: Any text.
        secrets: Values to mask wherever they appear (see `secret_values`).

    Returns:
        The masked text.
    """
    text = _mask_keyed(text)
    text = _FLAG.sub(
        lambda m: (
            m.group("key") + m.group("gap") + _label(len(m.group("val")))
            if _is_secret_key(m.group("key"))
            else m.group(0)
        ),
        text,
    )
    text = _mask_urls(text)
    text = _BEARER.sub(lambda m: m.group("head") + _label(len(m.group("val"))), text)
    return _replace_known(text, secrets)


def _mask_data(value, secrets, *, secret=False):
    """Mask a JSON-ready structure before it is serialised, so escaping can't re-spell it.

    Every string leaf goes through `mask`. A non-empty string under a secret-named key
    becomes ``set (length N)``. ``None`` and booleans are never touched. A number becomes a
    label string when it is under a secret key or equals a known value, so the text passes
    find no JSON number to break.
    """
    if isinstance(value, dict):
        return {
            mask(str(k), secrets): _mask_data(v, secrets, secret=_is_secret_key(str(k)))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_mask_data(v, secrets, secret=secret) for v in value]
    if isinstance(value, str):
        return _label(len(value)) if secret and value else mask(value, secrets)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        shown = str(value)
        if secret or mask(shown, secrets) != shown:
            return _label(len(shown))
    return value


def _unreadable(exc, secrets):
    """``(couldn't read: <reason>)``: the reason is masked in full, then cut."""
    reason = mask(str(exc) or type(exc).__name__, secrets)
    return f"(couldn't read: {display.one_line(reason, limit=200)})"


def _try_run(ctx, cmd):
    """Run a short read-only command; return its stripped stdout, or None on any failure."""
    try:
        result = ctx.run(cmd, timeout=COMMAND_TIMEOUT)
    except Exception:  # noqa: BLE001 - a missing tool must not stop the bundle
        return None
    return result.out.strip() or None if result.rc == 0 else None


def _versions(ctx):
    fastmcp = _try_run(
        ctx,
        [
            str(mcp_env.mcp_python(ctx.repo_root)),
            "-c",
            "import importlib.metadata as m; print(m.version('fastmcp'))",
        ],
    )
    return {
        "embeddington": update_record.clone_version(ctx.repo_root, ctx.run),
        "python": platform_module.python_version(),
        "docker_server": _try_run(ctx, ["docker", "version", "--format", "{{.Server.Version}}"])
        or "unknown",
        "docker_compose": _try_run(ctx, ["docker", "compose", "version", "--short"]) or "unknown",
        "fastmcp": fastmcp or "unknown",
    }


def _settings(ctx):
    values, warning = settings.load_or_defaults(ctx)
    shown = [{**asdict(v), "level": str(v.level)} for v in settings.view(ctx, values)]
    return {"settings": shown, "warning": warning}


def _status_doc(ctx, deps):
    from installer import status

    if deps is None:
        from installer import cli

        deps = cli._production_deps(ctx.repo_root, None, ctx.run)
    return status.collect_status(
        deps,
        run=ctx.run,
        repo_root=ctx.repo_root,
        env=ctx.env,
        home=ctx.home,
        platform="darwin" if ctx.platform == "darwin" else "linux",
    )


def _claude_block(status_doc, error, secrets):
    """The ``claude`` block of the status document, or why status couldn't be read.

    This is all the Claude wiring holds besides ``mcp_clients.json``: Claude Desktop's
    config and ``~/.claude.json`` are never read.
    """
    return _unreadable(error, secrets) if status_doc is None else status_doc["claude"]


def _journal(ctx):
    path = runlog.log_path(ctx.state_dir())
    try:
        lines = path.read_text(errors="replace").splitlines()
    except FileNotFoundError:
        return "(no run journal yet)"
    return "\n".join(lines[-JOURNAL_LINES:])


def _service_log(ctx, service, lines, secrets):
    """Return ``(text, readable)`` for one service's log tail; never raises."""
    cmd = ["docker", "compose", "logs", "--tail", str(lines), service]
    try:
        result = ctx.run(cmd, cwd=ctx.repo_root / "consumer", timeout=COMMAND_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - timeouts and a missing docker end up here
        return _unreadable(exc, secrets), False
    if result.rc != 0:
        reason = RuntimeError((result.err or result.out).strip() or f"rc {result.rc}")
        return _unreadable(reason, secrets), False
    return result.out.rstrip("\n") or "(no output)", True


def _service_logs(ctx, services, lines, secrets):
    """Return ``(text, any_readable)`` for the services' log tails, headed per service."""
    blocks, readable = [], False
    for svc in services:
        text, ok = _service_log(ctx, svc, lines, secrets)
        blocks.append(f"== {svc} ==\n{text}\n")
        readable = readable or ok
    return "\n".join(blocks), readable


def logs_report(ctx, *, service, lines):
    """Return recent container logs, masked, and whether any service could be read.

    Args:
        ctx: The EngineContext.
        service: ``qdrant``, ``arango`` or ``embed``, or None for all three.
        lines: How many trailing lines per service.

    Returns:
        ``(text, any_readable)``: the text is headed per service, and a service that can't
        be read says why.
    """
    services = SERVICES if service is None else (service,)
    secrets = _safe_secrets(ctx)
    text, readable = _service_logs(ctx, services, lines, secrets)
    return mask(text, secrets), readable


def logs_text(ctx, *, service, lines):
    """Return recent container logs, masked (see `logs_report`)."""
    return logs_report(ctx, service=service, lines=lines)[0]


def _safe_secrets(ctx):
    try:
        return secret_values(ctx)
    except Exception:  # noqa: BLE001 - the pattern masks still apply without the list
        return []


def _fence(body, lang):
    return f"```{lang}\n{body.replace('```', chr(39) * 3)}\n```"


def _json(value, secrets):
    """Mask the data, then serialise it: JSON escaping can't re-spell a masked secret."""
    return _fence(json.dumps(_mask_data(value, secrets), indent=2, default=str), "json")


def _mask_section(body, secrets):
    """The per-section masking pass."""
    return mask(body, secrets)


def _mask_whole(text, secrets):
    """The final masking pass over the assembled bundle."""
    return mask(text, secrets)


def build_bundle(ctx, *, deps=None):
    """Assemble the debug bundle as Markdown.

    Sections, in order: Versions, Machine, Settings, Status, Pending changes, Open
    errors, Claude wiring, Run journal, Service logs. A section whose collection fails
    says ``(couldn't read: <reason>)`` and the rest carry on. Each section is masked, and
    so is the whole.

    Args:
        ctx: The EngineContext.
        deps: The step-function bundle ``status`` needs (default: the production one).

    Returns:
        The Markdown text.
    """
    secrets = _safe_secrets(ctx)
    state = ctx.state_dir()
    holder = {}

    def status_section():
        try:
            holder["doc"] = _status_doc(ctx, deps)
        except Exception as exc:  # noqa: BLE001 - reported in this section and in the wiring one
            holder["error"] = exc
            raise
        return _json(holder["doc"], secrets)

    def wiring_section():
        clients = mcp_clients.read_clients(env=ctx.env, home=ctx.home)
        block = _claude_block(holder.get("doc"), holder.get("error"), secrets)
        return _json({"status": block, "clients": clients}, secrets)

    plan = [
        ("Versions", lambda: _json(_versions(ctx), secrets)),
        ("Machine", lambda: _json(findings_to_json(collect_findings(ctx)), secrets)),
        ("Settings", lambda: _json(_settings(ctx), secrets)),
        ("Status", status_section),
        (
            "Pending changes",
            lambda: _json([p.public() for p in pending.list_proposals(ctx)], secrets),
        ),
        ("Open errors", lambda: _json(cards.recent_cards(state, ERROR_CARDS), secrets)),
        ("Claude wiring", wiring_section),
        ("Run journal", lambda: _fence(_journal(ctx), "text")),
        (
            "Service logs",
            lambda: _fence(_service_logs(ctx, SERVICES, BUNDLE_LOG_LINES, secrets)[0], "text"),
        ),
    ]
    parts = [
        "# embeddington debug bundle",
        f"Made {ctx.now().isoformat(timespec='seconds')}. Give this file to your own Claude "
        "and say what went wrong. Passwords, tokens and keys are masked as "
        "`set (length N)`.",
    ]
    for name, collect in plan:
        try:
            body = collect()
        except Exception as exc:  # noqa: BLE001 - one bad section must not stop the bundle
            body = _unreadable(exc, secrets)
        parts.append(f"## {name}\n\n{_mask_section(body, secrets)}")
    return _mask_whole("\n\n".join(parts) + "\n", secrets)


def write_bundle(ctx, text):
    """Write the bundle to ``<state>/bundles/embeddington-debug-<UTC stamp>.md`` (0600).

    Args:
        ctx: The EngineContext.
        text: The bundle.

    Returns:
        The file's path.

    Raises:
        SetupError: EMB-74 when the file can't be written.
    """
    stamp = ctx.now().astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = ctx.state_dir() / "bundles" / f"embeddington-debug-{stamp}.md"
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.parent.chmod(0o700)
        files.write_private(path, text)
    except OSError as exc:
        raise SetupError(
            "EMB-74",
            f"Couldn't write the debug bundle to {path}.",
            "Check that there is free disk space and that the folder is writable, then run: "
            "embeddington bundle",
        ) from exc
    return path


def _feed_stdin(cmd, text):
    """Run ``cmd`` with ``text`` on stdin; True on exit 0. The seam tests replace."""
    done = subprocess.run(  # noqa: S603 - argv list, tool found by `which`
        cmd,
        input=text,
        text=True,
        timeout=CLIPBOARD_TIMEOUT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    return done.returncode == 0


def copy_to_clipboard(ctx, text):
    """Copy ``text`` with the first clipboard tool that is there and works.

    Tries pbcopy, wl-copy, ``xclip -selection clipboard`` and, on WSL2, clip.exe, with a
    5 second limit each.

    Args:
        ctx: The EngineContext.
        text: What to copy.

    Returns:
        True when a tool took it. Never raises.
    """
    tools = [("pbcopy",), ("wl-copy",), ("xclip", "-selection", "clipboard")]
    if ctx.platform == "wsl2":
        tools.append(("clip.exe",))
    for name, *rest in tools:
        try:
            exe = ctx.which(name)
            if exe and _feed_stdin([exe, *rest], text):
                return True
        except Exception:  # noqa: BLE001 - the copy is a convenience; the file is the deliverable
            continue
    return False
