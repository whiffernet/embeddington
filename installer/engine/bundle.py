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

_MASKED = r"set \(length \d+\)"
# KEY=value, KEY: value and "KEY": "value". The unquoted value is possessive so a value
# that is already masked (`set (length 9)`) is skipped instead of masked a second time.
_KEYED = re.compile(
    r"""(?P<q>["']?)(?P<key>[A-Za-z0-9_.-]+)(?P=q)(?P<sep>\s*[=:]\s*)"""
    r"""(?P<val>"(?:[^"\\\n]|\\.)*"|'[^'\n]*'|[^\s"',}]++(?!\ \(length\ \d+\)))"""
)
_USERINFO = re.compile(r"(?P<head>[A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]*:)(?P<pw>[^\s/]*)(?=@)")
_BEARER = re.compile(r"(?P<head>\bBearer\s+)(?P<val>[A-Za-z0-9._~+/=-]{4,})", re.I)
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=\s*(.*?)\s*$")


def _label(length):
    return f"set (length {length})"


def _unquote(value):
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _userinfo_passwords(value):
    """Return the passwords of every ``scheme://user:pass@`` in ``value``, raw and decoded."""
    found = []
    for hit in _USERINFO.finditer(value):
        raw = hit.group("pw")
        found.extend([raw, urllib.parse.unquote(raw)])
    return found


def _pairs_from_env_file(path):
    """Yield ``(key, value)`` for each assignment in a dotenv file; unreadable gives none."""
    try:
        lines = Path(path).read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return
    for line in lines:
        hit = _ENV_LINE.match(line)
        if hit and not line.lstrip().startswith("#"):
            yield hit.group(1), _unquote(hit.group(2))


def secret_values(ctx):
    """Collect the secret values this machine holds, longest first.

    Sources are ``consumer/.env``, ``mcp/.env`` and ``ctx.env``: the value of every
    secret-named key, plus the password of any ``scheme://user:pass@`` URL found in any
    value there (as written and percent-decoded).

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
        if SECRET_KEY.search(key):
            values.add(value)
        values.update(_userinfo_passwords(value))
    kept = [v for v in values if len(v) >= MIN_SECRET_LENGTH]
    return sorted(kept, key=lambda v: (-len(v), v))


def _mask_keyed(hit):
    if not SECRET_KEY.search(hit.group("key")):
        return hit.group(0)
    value = hit.group("val")
    inner = _unquote(value)
    if re.fullmatch(_MASKED, inner):
        return hit.group(0)
    quote = value[0] if inner != value else ""
    return f"{hit.group('q')}{hit.group('key')}{hit.group('q')}{hit.group('sep')}" + (
        f"{quote}{_label(len(inner))}{quote}"
    )


def mask(text, secrets):
    """Replace secret values in ``text`` with ``set (length N)``.

    Known values go first, longest first, so a value that contains a shorter one leaves
    no tail. Then, regardless of the list: secret-named keys in ``KEY=value``,
    ``KEY: value`` and JSON forms, the password of ``scheme://user:pass@`` (the user part
    stays) and ``Bearer`` tokens. Masking masked text changes nothing.

    Args:
        text: Any text.
        secrets: Values to mask wherever they appear (see `secret_values`).

    Returns:
        The masked text.
    """
    for secret in sorted(set(secrets), key=len, reverse=True):
        if secret:
            text = text.replace(secret, _label(len(secret)))
    text = _KEYED.sub(_mask_keyed, text)
    text = _USERINFO.sub(lambda m: m.group("head") + _label(len(m.group("pw"))), text)
    return _BEARER.sub(lambda m: m.group("head") + _label(len(m.group("val"))), text)


def _reason(exc):
    return display.one_line(str(exc) or type(exc).__name__, limit=200)


def _unreadable(exc):
    return f"(couldn't read: {_reason(exc)})"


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


def _claude_wiring(status_doc, error):
    """The status ``claude`` block plus the client names and versions, nothing more."""
    block = _unreadable(error) if status_doc is None else status_doc["claude"]
    return {"status": block}


def _journal(ctx):
    path = runlog.log_path(ctx.state_dir())
    try:
        lines = path.read_text(errors="replace").splitlines()
    except FileNotFoundError:
        return "(no run journal yet)"
    return "\n".join(lines[-JOURNAL_LINES:])


def _service_log(ctx, service, lines):
    """Return one service's log tail, or ``(couldn't read: ...)``; never raises."""
    cmd = ["docker", "compose", "logs", "--tail", str(lines), service]
    try:
        result = ctx.run(cmd, cwd=ctx.repo_root / "consumer", timeout=COMMAND_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - timeouts and a missing docker end up here
        return _unreadable(exc)
    if result.rc != 0:
        return _unreadable(RuntimeError((result.err or result.out).strip() or f"rc {result.rc}"))
    return result.out.rstrip("\n") or "(no output)"


def _service_logs(ctx, services, lines):
    return "\n".join(f"== {svc} ==\n{_service_log(ctx, svc, lines)}\n" for svc in services)


def logs_text(ctx, *, service, lines):
    """Return recent container logs, masked.

    Args:
        ctx: The EngineContext.
        service: ``qdrant``, ``arango`` or ``embed``, or None for all three.
        lines: How many trailing lines per service.

    Returns:
        The text, headed per service. A service that can't be read says why.
    """
    services = SERVICES if service is None else (service,)
    return mask(_service_logs(ctx, services, lines), _safe_secrets(ctx))


def _safe_secrets(ctx):
    try:
        return secret_values(ctx)
    except Exception:  # noqa: BLE001 - the pattern masks still apply without the list
        return []


def _fence(body, lang):
    return f"```{lang}\n{body.replace('```', chr(39) * 3)}\n```"


def _json(value):
    return _fence(json.dumps(value, indent=2, default=str), "json")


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
        return _json(holder["doc"])

    def wiring_section():
        doc = _claude_wiring(holder.get("doc"), holder.get("error"))
        doc["clients"] = mcp_clients.read_clients(env=ctx.env, home=ctx.home)
        return _json(doc)

    plan = [
        ("Versions", lambda: _json(_versions(ctx))),
        ("Machine", lambda: _json(findings_to_json(collect_findings(ctx)))),
        ("Settings", lambda: _json(_settings(ctx))),
        ("Status", status_section),
        ("Pending changes", lambda: _json([p.public() for p in pending.list_proposals(ctx)])),
        ("Open errors", lambda: _json(cards.recent_cards(state, ERROR_CARDS))),
        ("Claude wiring", wiring_section),
        ("Run journal", lambda: _fence(_journal(ctx), "text")),
        ("Service logs", lambda: _fence(_service_logs(ctx, SERVICES, BUNDLE_LOG_LINES), "text")),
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
            body = _unreadable(exc)
        parts.append(f"## {name}\n\n{mask(body, secrets)}")
    return mask("\n\n".join(parts) + "\n", secrets)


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
