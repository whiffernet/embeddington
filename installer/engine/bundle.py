"""The debug bundle: one Markdown file a person hands to their own Claude.

It collects versions, the machine, settings, status, pending changes, recent errors, the
Claude wiring, the run journal, a background run's output and the container logs, and it
never holds a secret.
Masking is defence in depth:

1. every secret value found in ``consumer/.env``, ``mcp/.env`` and the environment is
   masked wherever it appears, as ``set (length N)``;
2. so are the values of secret-named keys (``KEY=value``, ``KEY: value``,
   ``"KEY": "value"``), secret-named ``--flags`` and ``Bearer`` tokens, and the whole
   userinfo of a URL (``user:pass`` in ``scheme://user:pass@host``, the user included,
   or a ``TOKEN``), read both as this module reads it and as run.log does, whatever the
   list holds. Every layer marks spans on the original text and the spans are merged,
   so no layer can split or hide another's;
3. JSON is masked as data before it is serialised. Each section is masked, then the
   assembled bundle is masked once more; a fenced JSON block is masked as data in those
   passes too, so it always stays valid JSON.

Last, the person's home folder and account name are taken out (`installer.engine.personal`):
people attach bundles to public issues.

Some over-masking is accepted. Claude Desktop's config and ``~/.claude.json`` are never
read: they can hold other MCP servers' passwords.
"""

import bisect
import json
import platform as platform_module
import re
import subprocess
import urllib.parse
from dataclasses import asdict
from datetime import timezone
from pathlib import Path

import installer.handover  # noqa: F401 - first: it ends an older version's update

# isort: split
from installer import background, mcp_clients, mcp_env, runlog, update_record, windows_side
from installer.engine import cards, display, files, history, pending, personal, reading, settings
from installer.engine.findings import collect_findings, findings_to_json
from installer.errors import SetupError

SECRET_KEY = re.compile(r"(PASSWORD|PASSWD|TOKEN|SECRET|API_KEY|APIKEY|CREDENTIAL|_KEY$)", re.I)

SERVICES = ("qdrant", "arango", "embed")
DEFAULT_LOG_LINES = 100
MAX_LOG_LINES = 1000
BUNDLE_LOG_LINES = 50
JOURNAL_LINES = 200
RUN_OUTPUT_LINES = 200
ERROR_CARDS = 20
RECENT_ERRORS_NOTE = (
    "Newest first. `finished_since` names the first install or update that finished after the "
    "error, so an error that has one is probably solved."
)
MIN_SECRET_LENGTH = 4
COMMAND_TIMEOUT = 30
CLIPBOARD_TIMEOUT = 5

EXTRA_SECRET_KEY = re.compile(r"(API[-_]?KEY|_PASS$|AUTHORIZATION)", re.I)

_MASKED_RE = re.compile(r"set \(length \d+\)")
# A secret-named key, its separator and, for a quoted value, the opening quote. Only the
# key is matched, never the value, so a non-secret key's text is scanned like any other.
_KEY_AT = re.compile(
    r"""(?<![A-Za-z0-9_.-])(?P<key>[A-Za-z0-9_.-]+)(?P<close>(?:\\?["'])?)"""
    r"""(?P<sep>[ \t]*[=:][ \t]*)(?P<open>(?:\\?["'])?)"""
)
# `--flag value`: the flag may not follow a word character or a dash.
_FLAG_KEY = re.compile(r"--[A-Za-z0-9_.-]+")
_FLAG_VALUE = re.compile(r"[ \t]+(?!set \(length )(\S+)")
_WORD_OR_DASH = re.compile(r"[\w-]")
_BEARER = re.compile(r"\bBearer\s+(?P<val>[A-Za-z0-9._~+/=-]{4,})", re.I)
_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_.-]*)\s*=(.*)$")
_NON_SPACE = re.compile(r"\S*")
_JSON_BLOCK = re.compile(r"^```json\n(.*?)\n```$", re.S | re.M)
# Under a secret-named key only these are not secrets: a literal, or the start/end of a
# container (trailing commas allowed). Numbers are masked. A literal followed by more
# text only counts in JSON text (a quoted key), where `null,` ends the value.
_PLAIN_LEAD = re.compile(r"(?:null|none|true|false)\s*[,}\]]", re.I)
_PLAIN_VALUE = re.compile(r"(?:null|none|true|false|[{\[]\]?}?),*", re.I)
# A known value of all digits shorter than this counts only as a whole number: not after
# a word character or a dot, not before another digit or a decimal part.
_WHOLE_NUMBER_BELOW = 6
_NUMBER_BEFORE = re.compile(r"[\w.]")
_NUMBER_AFTER = re.compile(r"\d|\.\d")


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
    password after the first colon; with no colon and no slash, the whole userinfo is the
    secret (``https://TOKEN@host``). The mask hides the user too (`_url_spans`).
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


def _url_secret_spans(text, labels=None, *, also_whole=False):
    """Yield ``(start, end)`` of the userinfo secret after each ``://`` in ``text``.

    The scheme is not matched, so a URL glued to other characters is still found. Each
    run of non-space text after ``://`` is looked at once, so the scan is linear. A label
    already in the text (``labels`` maps its start to its end) counts as part of the run,
    so ``http://me@x.com:set (length 6)@h`` still reads as one URL on a second pass.
    With ``also_whole``, a URL whose secret is a password also yields its whole
    userinfo, from just after the ``://``, the user before the password included.
    """
    labels = labels or {}
    i = 0
    while True:
        i = text.find("://", i)
        if i < 0:
            return
        start = i + 3
        end = _NON_SPACE.match(text, start).end()
        while end - 3 in labels:  # the run stopped at the space after a label's "set"
            end = _NON_SPACE.match(text, labels[end - 3]).end()
        span = _userinfo_span(text[start:end])
        if span is not None and span[0] < span[1]:
            yield start + span[0], start + span[1]
            if also_whole and span[0]:
                yield start, start + span[1]
        i = max(end, start)


def _labels_unspaced(text, labels):
    """``text`` with the spaces in each label made ``_``: the same length, so a span found
    in it is a span of ``text``, and each label reads as one word, like the value it hid."""
    parts, done = [], 0
    for start, end in labels:
        parts += [text[done:start], text[start:end].replace(" ", "_")]
        done = end
    parts.append(text[done:])
    return "".join(parts)


def _url_spans(text, labels=()):
    """Yield ``(start, end)`` of each URL's whole userinfo in ``text``, read two ways.

    One reading is this module's own (`_url_secret_spans`): the first ``://``, its run of
    non-space text, and that run's last ``@``. The other is run.log's
    (`runlog.userinfo_spans`). Each hides shapes the other misses: run.log's a token
    followed by a later ``@`` (``TOKEN@host/repo.git@v1``) or a URL glued after another,
    this one's a password holding a raw ``@`` and then a raw ``/`` (``u:p@ss/word@host``).
    So both are masked, and one `mask` call hides at least what run.log hides and at
    least what it hid before. The user goes with the password, as in run.log: a token can
    sit where the user name goes (``TOKEN:x-oauth-basic@``).

    The password alone is yielded too, as it always was: where a label follows the
    ``://``, the whole userinfo starts inside it and `_merge` drops that span, and the
    password would show without its own. Text that holds a label is read run.log's way
    twice. On the text itself a label's spaces end every userinfo, as they do in run.log.
    On a copy whose labels have no spaces, a label reads as the value it hid; a span of
    the copy's that takes in a label is left out, so a second pass masks no more than the
    first: run.log reads a password holding ``://`` for 256 characters, and a label
    shorter than the text it hid could bring a later ``@`` into that reach. With no label
    the two are the same, and it is read once. The scans are linear.

    Args:
        text: Any text.
        labels: ``(start, end)`` of each ``set (length N)`` already in the text, in order.

    Yields:
        ``(start, end)`` of a userinfo, or of the password in it, ending just before that
        userinfo's last ``@``. Never an empty one.
    """
    labels = list(labels)
    yield from _url_secret_spans(text, dict(labels), also_whole=True)
    yield from ((start, end) for start, end in runlog.userinfo_spans(text) if start < end)
    if not labels:
        return
    starts = [start for start, _ in labels]
    for start, end in runlog.userinfo_spans(_labels_unspaced(text, labels)):
        k = bisect.bisect_left(starts, end)  # the labels that start before this span ends
        if start < end and (k == 0 or labels[k - 1][1] <= start):
            yield start, end


def _userinfo_secrets(value):
    """Return the URL userinfo secrets in ``value``, raw and percent-decoded.

    Each URL either reading finds (`_url_spans`) gives its whole userinfo and, when that
    holds a ``:``, the part after the first one, the password alone. So a token sent as
    the user name (``TOKEN:x-oauth-basic@``) is a known value, and so is a password
    echoed on its own. A user name is never taken apart from its password.
    """
    spans = list(_url_spans(value))
    for start, end in runlog.userinfo_spans(value):
        colon = value.find(":", start, end)
        if 0 <= colon < end - 1:
            spans.append((colon + 1, end))
    found = []
    for start, end in spans:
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
    ``# comment`` removed), plus, for any URL found in any value there, the secret part
    of its userinfo (the password, or a token) and the whole userinfo, each as written
    and percent-decoded.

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
    line, else the end of the line.

    Each closing-quote candidate bounds the newline search, so the text up to the result
    is read once and one long line of quoted values stays linear.
    """
    i = start
    while True:
        close = text.find(opener, i)
        newline = text.find("\n", i, len(text) if close < 0 else close)
        if newline >= 0:
            return newline
        if close < 0:
            return len(text)
        if opener != '"' or close == start or text[close - 1] != "\\":
            return close
        i = close + 1


def _keyed_spans(text):
    """Spans of the value of every secret-named key, wherever the key sits.

    A quoted value runs to its closing quote on the same line (else to the line end), a
    ``=`` value to the next whitespace, and a ``:`` value to the end of the line unless
    it is a literal or an empty container (`_PLAIN_VALUE`, or `_PLAIN_LEAD` after a quoted
    key). A value that starts with a label is skipped, and its text is still scanned for
    other keys. The line end is found once per line, so one long line stays linear.
    """
    spans, scan, line_end, value_end = [], 0, -1, -1
    while True:
        hit = _KEY_AT.search(text, scan)
        if hit is None:
            return spans
        scan = hit.end()
        if not _is_secret_key(hit.group("key")):
            continue
        start, opener = hit.end(), hit.group("open")
        if _MASKED_RE.match(text, start):
            continue
        if opener:
            end = _quoted_end(text, start, opener)
        elif "=" in hit.group("sep"):
            end = _NON_SPACE.match(text, start).end()
        else:
            if start > line_end:
                line_end = text.find("\n", start)
                line_end = len(text) if line_end < 0 else line_end
                value_end = line_end
                while value_end > start and text[value_end - 1].isspace():
                    value_end -= 1
            end = max(start, value_end)
            if _PLAIN_VALUE.fullmatch(text, start, end) or (
                hit.group("close") and _PLAIN_LEAD.match(text, start, end)
            ):
                continue
        if end > start:
            spans.append((start, end))
            scan = end


def _flag_spans(text, edges=frozenset()):
    """Spans of the value after every secret-named ``--flag``.

    A flag with no value ends where its name ends, and so does every ``--`` inside that
    name, so the scan skips the name and stays linear. A non-secret flag's value is
    scanned too: in ``--quiet --server.password X`` the second flag is not its value. A
    flag right after a label (``edges``) is glued to it, as it was to the masked value.
    """
    spans, pos = [], 0
    while True:
        at = text.find("--", pos)
        if at < 0:
            return spans
        if at and (at in edges or _WORD_OR_DASH.match(text, at - 1)):
            pos = at + 1
            continue
        key = _FLAG_KEY.match(text, at)
        if key is None:
            pos = at + 2
            continue
        value = _FLAG_VALUE.match(text, key.end())
        if value is None:
            pos = key.end()
        elif _is_secret_key(key.group()):
            spans.append(value.span(1))
            pos = value.end()
        else:
            pos = value.start(1)


def _is_whole_number(text, start, end, edges):
    """True when ``text[start:end]`` is not glued to a word, a dot, more digits or a label."""
    if start in edges or end in edges:
        return False
    before = start and _NUMBER_BEFORE.match(text, start - 1)
    return not before and not _NUMBER_AFTER.match(text, end)


def _known_spans(text, secrets, edges=frozenset()):
    """Spans of every occurrence of every known value, in each of its JSON spellings.

    Each spelling is found with a `str.find` loop. Overlapping occurrences of one spelling
    come back as one span. An all-digit value shorter than 6 characters counts only as a
    whole number, so a secret ``12000`` leaves ``120001`` and ``12000.5`` alone; a label's
    edge (``edges``) glues like a digit would.

    Returns:
        ``(spans, own_length)``. ``own_length`` maps the span of a lone occurrence of an
        escaped spelling to the secret's own length, for its label.
    """
    forms = {}
    for secret in secrets:
        for form in _spellings(secret) if secret else ():
            if form not in forms or len(form) == len(secret):  # as written wins
                forms[form] = len(secret)
    spans, own_length = [], {}
    for form, length in forms.items():
        size = len(form)
        whole = form.isdigit() and size < _WHOLE_NUMBER_BELOW
        runs: list[list[int]] = []  # [start, end, occurrences]
        at = text.find(form)
        while at >= 0:
            if not whole or _is_whole_number(text, at, at + size, edges):
                if runs and at <= runs[-1][1]:
                    runs[-1][1] = at + size
                    runs[-1][2] += 1
                else:
                    runs.append([at, at + size, 1])
            at = text.find(form, at + 1)
        for start, end, count in runs:
            spans.append((start, end))
            if count == 1 and length != size:
                own_length[(start, end)] = length
    return spans, own_length


def _structural_spans(text, labels, edges):
    """Spans the patterns find, whatever the list holds: keys, flags, URLs, Bearer."""
    spans = _keyed_spans(text)
    spans.extend(_flag_spans(text, edges))
    spans.extend(_url_spans(text, labels))
    spans.extend(m.span("val") for m in _BEARER.finditer(text) if m.start() not in edges)
    return spans


def _merge(spans, labels):
    """Merge the layers' spans, never touching a label already in the text.

    A span that starts inside a label is dropped. The rest are merged where they overlap
    or touch, then each merged span loses the parts that overlap a label.

    Args:
        spans: ``(start, end)`` pairs from every layer, in any order.
        labels: ``(start, end)`` of each ``set (length N)`` in the text, in order.

    Returns:
        Disjoint ``(start, end)`` pairs, in order.
    """
    if labels:
        starts = [start for start, _ in labels]

        def outside_labels(span):
            k = bisect.bisect_right(starts, span[0]) - 1
            return k < 0 or span[0] >= labels[k][1]

        spans = [span for span in spans if outside_labels(span)]
    merged: list[list[int]] = []
    for s, e in sorted(spans):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    clipped, k = [], 0
    for s, e in merged:
        while k < len(labels) and labels[k][1] <= s:
            k += 1
        j = k
        while j < len(labels) and labels[j][0] < e:
            if labels[j][0] > s:
                clipped.append((s, labels[j][0]))
            s = max(s, labels[j][1])
            j += 1
        if s < e:
            clipped.append((s, e))
    return clipped


def _render(text, spans, own_length):
    """Build the masked text in one pass: each span becomes one label."""
    out, pos = [], 0
    for start, end in spans:
        out.append(text[pos:start])
        out.append(_label(own_length.get((start, end), end - start)))
        pos = end
    out.append(text[pos:])
    return "".join(out)


def mask(text, secrets):
    """Replace secret values in ``text`` with ``set (length N)``.

    Every layer reports the spans it would mask in the original text, so no layer sees
    another's output and none can split or shield another's value:

    - the value of any secret-named key (``SECRET_KEY`` plus ``EXTRA_SECRET_KEY``) in
      ``KEY=value`` (to the next whitespace), ``KEY: value`` (to the end of the line) and
      quoted form (to the closing quote on the same line, else to the line end), wherever
      the key sits, inside a longer string included;
    - the value of a secret-named ``--flag``;
    - the whole userinfo of a URL, the user included (``scheme://user:pass@``,
      ``scheme://TOKEN@``), read two ways (`_url_spans`): this module's own reading and
      run.log's (`runlog.userinfo_spans`). So each call hides every URL credential
      run.log hides, and all it hid before. A password holding an ASCII space, and a
      token or user name holding a raw ``/``, still show, as they do in run.log;
    - ``Bearer`` tokens;
    - every occurrence of each known value, as written and in its JSON spellings. An
      all-digit value under 6 characters counts only as a whole number.

    A span that starts inside an existing ``set (length N)`` is dropped and the others
    are clipped around it, so no label is rewritten. A label also reads as the value it
    replaced: a URL runs through it, and a flag, ``Bearer`` or short number glued to it
    stays glued. So masking masked text changes nothing, short of a URL whose userinfo
    held a masked value with a space (a no-break space counts) or an ``@`` in it, which a
    second pass masks more.
    Spans that overlap or touch merge, and each merged span becomes one label. N is the
    span's length in the text, except for a lone occurrence of a known value's
    JSON-escaped spelling, which reports the secret's own length.

    Over-masking is accepted. ``null``, booleans and empty containers under a secret key
    are left alone; numbers there are masked.

    Args:
        text: Any text.
        secrets: Values to mask wherever they appear (see `secret_values`).

    Returns:
        The masked text.
    """
    labels = [m.span() for m in _MASKED_RE.finditer(text)]
    edges = {edge for span in labels for edge in span}
    spans = _structural_spans(text, labels, edges)
    known, own_length = _known_spans(text, secrets, edges)
    spans.extend(known)
    if not spans:
        return text
    return _render(text, _merge(spans, labels), own_length)


def _mask_data(value, secrets, *, secret=False):
    """Mask a JSON-ready structure before it is serialised, so escaping can't re-spell it.

    Every string leaf goes through `mask`. A non-empty string under a secret-named key
    becomes ``set (length N)``, unless it already is one, so masking a masked structure
    changes nothing. Being under a secret key is inherited all the way down, through dicts
    and lists alike: ``{"password": {"value": X}}`` masks X. ``None`` and booleans are
    never touched. A number (never a bool) becomes a label string when it is under a
    secret key or when `mask` would change its text, so no JSON number is left half masked.
    """
    if isinstance(value, dict):
        return {
            mask(str(k), secrets): _mask_data(v, secrets, secret=secret or _is_secret_key(str(k)))
            for k, v in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_mask_data(v, secrets, secret=secret) for v in value]
    if isinstance(value, str):
        if secret and value and not _MASKED_RE.fullmatch(value):
            return _label(len(value))
        return mask(value, secrets)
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
            "-P",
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


def status_document(ctx, *, deps=None):
    """The status document: what the app, ``embeddington status`` and the bundle all show.

    Everything it asks has a time limit (`installer.engine.reading`), so it always ends. A flow
    that wants the document at its own pace calls `installer.status.collect_status` itself.

    Args:
        ctx: The EngineContext.
        deps: The step-function bundle ``status`` needs (default: the production one, which
            never says yes to a proposal).

    Returns:
        The document (see `installer.status.collect_status`). While something didn't answer in
        time it has ``unavailable`` too: the error card by section (``stack``, ``claude``,
        ``updates``), whose fields say "unknown" or None.
    """
    from installer import status

    late = reading.Reading(ctx)
    ctx = late.ctx
    if deps is None:
        import argparse

        from installer import cli

        # Shaped like parsed args: the proposal queue reads args.yes. A reader never says yes.
        args = argparse.Namespace(yes=False)
        deps = cli._production_deps(ctx.repo_root, args, ctx.run, reading=late)
    doc = status.collect_status(
        deps,
        run=ctx.run,
        repo_root=ctx.repo_root,
        env=ctx.env,
        home=ctx.home,
        platform="darwin" if ctx.platform == "darwin" else "linux",
    )
    if ctx.platform == "wsl2":
        # Another reading may have waited for Windows a moment ago. Then this one didn't start
        # PowerShell for the schedule, and so never saw it run out of time.
        try:
            windows_side.dont_wait_again(**windows_side.LOOK)
        except subprocess.TimeoutExpired as err:
            late.unavailable.setdefault("updates", cards.card(reading.ran_out(err)))
    return {**doc, "unavailable": late.unavailable} if late.unavailable else doc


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


def _background_run(state_dir, secrets):
    """How the last background run went, and the end of what it printed."""
    run = background.read(state_dir)
    if run is None:
        return "(no background run yet)"
    said = f"Flow: {run['flow'] or 'unknown'}. State: {run['state'] or 'unknown'}."
    try:
        lines = background.tail_lines(background.place_in(state_dir) / "output.log")
    except OSError as exc:
        return f"{said}\n\n{_unreadable(exc, secrets)}"
    # A control character inside a secret would hide it from the masking.
    shown = "\n".join(display.clean(line) for line in lines[-RUN_OUTPUT_LINES:])
    return f"{said}\n\n{_fence(shown or '(no output)', 'text')}"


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


def _mask_markdown(text, secrets):
    """Mask bundle text: each fenced JSON block as data, everything else with `mask`.

    A JSON block is parsed, masked leaf by leaf and serialised again. Masking its text
    instead would let the escaping (``\\n``, ``\\"``) and the closing ``",`` move where a
    value starts or ends, and break the block.
    """
    out, pos = [], 0
    for block in _JSON_BLOCK.finditer(text):
        out.append(mask(text[pos : block.start()], secrets))
        try:
            data = json.loads(block.group(1))
        except ValueError:
            out.append(mask(block.group(0), secrets))
        else:
            out.append(_json(data, secrets))
        pos = block.end()
    out.append(mask(text[pos:], secrets))
    return "".join(out)


def _hide_data(value, who):
    """Take the person out of a JSON-ready structure: every string in it, keys included."""
    if isinstance(value, dict):
        return {personal.hide(key, who): _hide_data(item, who) for key, item in value.items()}
    if isinstance(value, list):
        return [_hide_data(item, who) for item in value]
    return personal.hide(value, who) if isinstance(value, str) else value


def _hide_person(text, who):
    """Take the person out of the finished bundle: the last thing done to it.

    A JSON block is handled as data, like `_mask_markdown` does, because JSON spells an
    accented name another way.
    """
    out, pos = [], 0
    for block in _JSON_BLOCK.finditer(text):
        out.append(personal.hide(text[pos : block.start()], who))
        try:
            data = json.loads(block.group(1))
        except ValueError:
            out.append(personal.hide(block.group(0), who))
        else:
            out.append(_fence(json.dumps(_hide_data(data, who), indent=2), "json"))
        pos = block.end()
    out.append(personal.hide(text[pos:], who))
    return "".join(out)


def _mask_section(body, secrets):
    """The per-section masking pass."""
    return _mask_markdown(body, secrets)


def _mask_whole(text, secrets):
    """The final masking pass over the assembled bundle."""
    return _mask_markdown(text, secrets)


def shareable_proposals(ctx):
    """The waiting changes as the bundle shows them.

    A company certificate names the person's company, and a bundle gets passed on, so that
    change is listed without the lines that name it.

    Args:
        ctx: The EngineContext.

    Returns:
        A list of JSON-ready dicts.
    """
    shown = [p.public() for p in pending.list_proposals(ctx)]
    for entry in shown:
        if entry["kind"] == "company-certificate":
            left_out = ["(left out: it can name your company)"]
            entry["preview"] = {**entry["preview"], "before": left_out}
            entry["params"] = dict.fromkeys(entry["params"], left_out[0])
    return shown


def recent_errors(state_dir, limit=ERROR_CARDS):
    """The last errors, newest first, each with the first good run that came after it.

    An install that got past an error keeps the error on record. Without this, a finished
    install looks as if it were still failing.

    Args:
        state_dir: The state directory.
        limit: Most errors to return.

    Returns:
        The cards of `cards.recent_cards`, each with ``finished_since``: ``"install at
        <time>"`` or ``"update at <time>"``, or None when no run has finished since.
    """
    runs = [
        (when, f"{run.get('flow')} at {run.get('at')}")
        for run in reversed(history.read(state_dir, limit=history.KEEP))
        if run.get("ok") is True and (when := update_record.read_time(run.get("at"))) is not None
    ]
    found = []
    for entry in cards.recent_cards(state_dir, limit):
        at = update_record.read_time(entry.get("at"))
        since = next((said for when, said in runs if at is not None and when >= at), None)
        found.append({**entry, "finished_since": since})
    return found


def build_bundle(ctx, *, deps=None):
    """Assemble the debug bundle as Markdown.

    Sections, in order: Versions, Machine, Settings, Status, Pending changes, Recent
    errors, Claude wiring, Run journal, Background run, Service logs. A section whose
    collection fails says ``(couldn't read: <reason>)`` and the rest carry on. Each section
    is masked, and so is the whole; then the person's home folder and account name are
    hidden.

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
            holder["doc"] = status_document(ctx, deps=deps)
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
            lambda: _json(shareable_proposals(ctx), secrets),
        ),
        (
            "Recent errors",
            lambda: f"{RECENT_ERRORS_NOTE}\n\n{_json(recent_errors(state), secrets)}",
        ),
        ("Claude wiring", wiring_section),
        ("Run journal", lambda: _fence(_journal(ctx), "text")),
        ("Background run", lambda: _background_run(state, secrets)),
        (
            "Service logs",
            lambda: _fence(_service_logs(ctx, SERVICES, BUNDLE_LOG_LINES, secrets)[0], "text"),
        ),
    ]
    parts = [
        "# embeddington debug bundle",
        f"Made {ctx.now().isoformat(timespec='seconds')}. Give this file to your own Claude "
        "and say what went wrong. Passwords, tokens and keys are masked as "
        "`set (length N)`, your home folder is shown as `~` and your account name as "
        "`<user>`. Before you post it in public, read it: a log line can still name a "
        "computer, a person or a company.",
    ]
    for name, collect in plan:
        try:
            body = collect()
        except Exception as exc:  # noqa: BLE001 - one bad section must not stop the bundle
            body = _unreadable(exc, secrets)
        parts.append(f"## {name}\n\n{_mask_section(body, secrets)}")
    return _hide_person(_mask_whole("\n\n".join(parts) + "\n", secrets), personal.person(ctx))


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
