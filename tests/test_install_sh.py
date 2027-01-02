"""Behaviour tests for install.sh's path logic, run as real bash.

install.sh is the one part of this project that runs before Python exists, so its logic is
otherwise untested — and it is also where the two defects this file guards used to live:
the bootstrap could not find an existing install, and it happily cloned into a macOS folder
that background jobs cannot read.

Each test extracts the function under test from the shipped script and runs it, so nothing
here can pass against a copy that has drifted from what users download.
"""

import contextlib
import json
import os
import pty
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from consumer import state_paths
from installer.engine import cards
from installer.errors import CODES, SetupError

_ROOT = Path(__file__).resolve().parents[1]
_INSTALL_SH = _ROOT / "install.sh"


def _extract(name):
    """The named shell function, verbatim from install.sh."""
    body = re.search(rf"^{name}\(\) \{{.*?^\}}", _INSTALL_SH.read_text(), re.S | re.M)
    assert body, f"install.sh no longer defines {name}()"
    return body.group(0)


def _bash(functions, script, env=None, prelude=""):
    """Run `script` with the given install.sh functions in scope."""
    source = "\n".join(_extract(f) for f in functions)
    proc = subprocess.run(
        ["bash", "-c", f"set -eu\n{source}\n{prelude}\n{script}"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


# --- URL credentials, scrubbed twice ----------------------------------------
#
# run.log gets lines from two writers: the launcher's redact_secrets (sed, URL_USERINFO)
# and the wizard's runlog.redact_urls (Python). One table, run through both: each must
# hide the credential and keep the host, and the two must print the same line. The
# userinfo is read one @ at a time, and the first piece that couldn't be part of one
# (a / with no : before it in the piece, as in a git ref or a query: repo.git@v1)
# ends it, so a later @ neither hides nor exposes it. A password holding a raw / runs on
# to its @. Only a space ends a URL. A scheme needs a letter in it.
_URL_CREDENTIALS = [
    # (line, the credential, what must stay readable)
    (
        "git+https://CANARYTOK@github.com/org/repo.git@v1.0",
        "CANARYTOK",
        "github.com/org/repo.git@v1.0",
    ),
    (
        "https://CANARYTOK@host.example/org/repo@main/info/refs",
        "CANARYTOK",
        "host.example/org/repo@main/info/refs",
    ),
    ("https://CANARYTOK@host.example/a/b?x=y@z", "CANARYTOK", "host.example/a/b?x=y@z"),
    (
        "pip install -ihttps://u:CANARYPW@pypi.example/simple pkg",
        "CANARYPW",
        "pypi.example/simple pkg",
    ),
    ("https://ci:CANARYPW@host.example/x.git", "CANARYPW", "host.example/x.git"),
    (
        "https://ci:CANARYPW@host.example/org/repo.git@v2",
        "CANARYPW",
        "host.example/org/repo.git@v2",
    ),
    ("https://CANARYTOK@host.example/x.git", "CANARYTOK", "host.example/x.git"),
    (
        "fatal: unable to access 'https://CANARYTOK@git.example/x.git/': 403",
        "CANARYTOK",
        "git.example/x.git/': 403",
    ),
    ("--index-url=https://u:CANARYPW@pypi.example/simple", "CANARYPW", "pypi.example/simple"),
    ("1https://u:CANARYPW@pypi.example/simple", "CANARYPW", "pypi.example/simple"),
    ("see https://h.example/x,https://u:CANARYPW@pypi.example/s", "CANARYPW", "pypi.example/s"),
    ("http://me@x.example:CANARYPW@h.example:8529/db", "CANARYPW", "h.example:8529/db"),
    (
        "git+ssh://git:CANARYPW@host.example:22/org/repo.git",
        "CANARYPW",
        "host.example:22/org/repo.git",
    ),
    # A run with no letter in it isn't a scheme, and can't swallow the URL after it (#184).
    ("12://x,https://u:CANARYPW@h.example/", "CANARYPW", "12://x,https://"),
    ("-://x,https://u:CANARYPW@h.example/", "CANARYPW", "-://x,https://"),
    ("1.2://h:9/x,https://u:CANARYPW@h.example/", "CANARYPW", "1.2://h:9/x,https://"),
    # Credentials that aren't valid URL syntax (#184). The canary sits on both sides of
    # the raw character, so hiding only half of the password still fails.
    ("https://u:CANARY'CANARY@h.example/x", "CANARY", "h.example/x"),
    ('https://u:CANARY"CANARY@h.example/x', "CANARY", "h.example/x"),
    ("https://u:CANARY/CANARY@h.example/x", "CANARY", "h.example/x"),
    ("https://me@x.example:CANARY/CANARY@h.example/db", "CANARY", "h.example/db"),
    ("https://u:CANARY/" + "x" * 300 + "CANARY@h.example/x", "CANARY", "h.example/x"),
    # A password holding ://, which the first version of #184 stopped hiding.
    ("https://u:CANARY://CANARY@h.example/x", "CANARY", "h.example/x"),
    ("https://://CANARY@h.example/p", "CANARY", "h.example/p"),
    ("pip: https://u:CANARY://x@pypi.example/simple", "CANARY", "pypi.example/simple"),
    ("https://me@x.example:CANARY://CANARY@h.example/x", "CANARY", "h.example/x"),
    # The longest such password both hide: 256 characters, as the first reading did.
    ("https://u:CANARY://" + "x" * 241 + "CANARY@h.example/x", "CANARY", "h.example/x"),
    # The launcher's sed counts that reach in bytes (LC_ALL=C), runlog in characters:
    # here 136 characters and 256 bytes, each é being two, so both hide it.
    ("https://u:CANARY://" + "é" * 120 + "xCANARY@h.example/x", "CANARY", "h.example/x"),
    # A password holding a raw / and then a raw @: hidden up to the last @ before the
    # next /, which a path@ref (repo.git@v1) can't reach, its / coming first.
    ("https://u:CANARY/A@CANARY@h.example/x", "CANARY", "h.example/x"),
    ("https://u:CANARY://A/B@CANARY@h.example/x", "CANARY", "h.example/x"),
    # Reading a password across :// can end at the @ of the next URL's user: the rest of
    # that URL's userinfo is hidden with it, not left in view.
    ("a://b,https://me@x.example:CANARY/x@h.example/p", "CANARY", "h.example/p"),
]
# Lines with no credentials: both writers leave them exactly as they are.
_NO_CREDENTIALS = [
    "git+https://github.com/org/repo@v1.0",
    "see https://pypi.org/simple/ and git@github.com:org/repo.git",
    "no url at all: user@example.com",
    "https://h.example/a@b/c?d=e@f",
    "write to admin@example.com, or to ops@corp.example, for access",
    "npm install pkg@1.2.3",
    "docker pull ghcr.io/org/img@sha256:0123abcd",
    "10:30://x@y",
]
# Hidden on purpose, though there may be no credential: a port and a later @ in the path
# is the same text as a password holding a raw / (host:8080/x@y, user:8080/x@host), so
# both writers read it as the password and hide it up to that @ (#184).
_HIDDEN_ON_PURPOSE = [
    # (line, what is hidden, what stays readable)
    ("https://h.example:8080/x@y", "h.example:8080/x", "https://***"),
    ("git+https://git.example:8443/org/repo.git@v1.2", "git.example:8443", "@v1.2"),
    # After a credential, too: the host goes with it, since the userinfo is read one @ at
    # a time and host:8443/org/repo.git@ reads as one more user:password@ (#184).
    ("https://ci:CANARYPW@git.example:8443/org/repo.git@v1.2", "CANARYPW", "@v1.2"),
    ("https://ci:CANARYPW@git.example:8443/org/repo.git@v1.2", "git.example:8443", "@v1.2"),
]
# Known limits: credentials both writers leave in view, on purpose, pinned to the exact
# line each prints so that a change to either is a decision. Each is text a URL without a
# credential can also hold, so hiding it would hide hosts and paths on ordinary lines, or
# would take a scan that runs on past the next URL:
#   - a space ends a URL, in a password too;
#   - a token, or a user, holding a raw / reads as a host and a path (host/repo.git@v1);
#   - a password holding a raw @ and, after it, a raw / reads as a userinfo, a host and a
#     path with an @ in it (user:pw@host/x@y), so only the part up to that first @ hides;
#   - a password holding :// is hidden up to 256 characters long; past that it shows,
#     all of it, or only the part up to the :// when the text before the :// reads as a
#     scheme (the rest is then a URL of its own, and is hidden as one). The launcher
#     counts bytes there: _LAUNCHER_COUNTS_BYTES;
#   - so does one over 256 characters that starts with //, the user's : making the ://.
# docs/troubleshooting.md says what a password must not hold, and to percent-encode it.
_KNOWN_LIMITS = [
    # (line, what both writers print)
    ("https://u:CANARY CANARY@h.example/x", "https://u:CANARY CANARY@h.example/x"),
    ("https://CANARY/CANARY@h.example/x", "https://CANARY/CANARY@h.example/x"),
    ("https://CANARY/x:CANARY@h.example/x", "https://CANARY/x:CANARY@h.example/x"),
    ("https://u:CANARY@A/CANARY@h.example/x", "https://***@A/CANARY@h.example/x"),
    (  # 257 characters: one past the longest :// password that hides
        "https://u:CANARY://" + "x" * 242 + "CANARY@h.example/x",
        "https://u:CANARY://***@h.example/x",
    ),
    (  # over 256 characters, starting with //
        "https://://" + "z" * 260 + "CANARY@h.example/p",
        "https://://" + "z" * 260 + "CANARY@h.example/p",
    ),
]
# The one place the two writers part, pinned to both lines: the 256 reach of a password
# holding :// is characters in runlog but bytes in the launcher, whose sed runs under
# LC_ALL=C (an é is two bytes, a € three, an emoji four). So a password of many
# non-ASCII characters, over 256 bytes but not over 256 characters, is hidden in the
# wizard's lines and shows in the launcher's own. runlog keeps counting characters, so
# it hides at least as much: counting bytes too would agree only by hiding less.
# docs/troubleshooting.md says so.
_LAUNCHER_COUNTS_BYTES = [
    # (line, what runlog prints, what the launcher prints)
    (  # 136 characters, 257 bytes: one byte past the launcher's reach
        "https://u:CANARY://" + "é" * 121 + "CANARY@h.example/x",
        "https://***@h.example/x",
        "https://u:CANARY://***@h.example/x",
    ),
    (  # 146 characters, 276 bytes, and no scheme before its ://
        "https://u:CANARY" + "é" * 130 + "://xCANARY@h.example/p",
        "https://***@h.example/p",
        "https://u:CANARY" + "é" * 130 + "://xCANARY@h.example/p",
    ),
]
# What the launcher writes where runlog writes ***@.
_SHELL_MASK = "***REDACTED***@"


def _python_scrub(line):
    from installer import runlog

    return runlog.redact_urls(line)


def _launcher_scrub(line):
    return _journal(
        'printf "%s\\n" "$LINE" | redact_secrets', env={"PATH": "/usr/bin:/bin", "LINE": line}
    )


def _launcher_scrub_lines(lines, env=None):
    """Every line through one redact_secrets run. Not stripped: a space is data here."""
    proc = subprocess.run(
        [
            "bash",
            "-c",
            f"set -eu\n{_url_constants()}\n{_extract('redact_secrets')}\nredact_secrets",
        ],
        input="".join(f"{line}\n" for line in lines),
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env or {"PATH": "/usr/bin:/bin"},
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.split("\n")[:-1]


_SCRUBBERS = [
    pytest.param(_python_scrub, id="runlog"),
    pytest.param(_launcher_scrub, id="install.sh"),
]


@pytest.mark.parametrize("scrub", _SCRUBBERS)
@pytest.mark.parametrize(
    "line, secret, kept", _URL_CREDENTIALS, ids=[str(n) for n in range(len(_URL_CREDENTIALS))]
)
def test_both_redactors_hide_url_credentials_and_keep_the_host(scrub, line, secret, kept):
    out = scrub(line)
    assert secret not in out, out
    assert kept in out, out


@pytest.mark.parametrize("scrub", _SCRUBBERS)
@pytest.mark.parametrize("line", _NO_CREDENTIALS)
def test_both_redactors_leave_lines_without_credentials_alone(scrub, line):
    assert scrub(line) == line


@pytest.mark.parametrize("scrub", _SCRUBBERS)
@pytest.mark.parametrize("line, hidden, kept", _HIDDEN_ON_PURPOSE)
def test_both_redactors_hide_a_port_and_a_later_at_alike(scrub, line, hidden, kept):
    out = scrub(line)
    assert hidden not in out, out
    assert kept in out, out


@pytest.mark.parametrize("scrub", _SCRUBBERS)
@pytest.mark.parametrize(
    "line, printed", _KNOWN_LIMITS, ids=[str(n) for n in range(len(_KNOWN_LIMITS))]
)
def test_both_redactors_print_the_known_limits_as_pinned(scrub, line, printed):
    assert scrub(line).replace(_SHELL_MASK, "***@") == printed


@pytest.mark.parametrize(
    "line, from_runlog, from_launcher",
    _LAUNCHER_COUNTS_BYTES,
    ids=[str(n) for n in range(len(_LAUNCHER_COUNTS_BYTES))],
)
def test_runlog_hides_what_the_launcher_shows_past_256_bytes(line, from_runlog, from_launcher):
    assert _python_scrub(line) == from_runlog
    assert _launcher_scrub(line).replace(_SHELL_MASK, "***@") == from_launcher


def _hides_all_the_launcher_hides(line, from_shell):
    """Whether runlog's line is the launcher's with more hidden: runlog over the launcher's
    line prints runlog's own. Text the launcher hid can't come back, so a runlog line that
    shows any of it fails."""
    from_runlog = _python_scrub(line)
    return _python_scrub(from_shell.replace(_SHELL_MASK, "***@")) == from_runlog


# Every table row but _LAUNCHER_COUNTS_BYTES: the two lines must be the same.
_ALL_ROWS = [row[0] for row in _URL_CREDENTIALS + _HIDDEN_ON_PURPOSE + _KNOWN_LIMITS]
_ALL_ROWS += _NO_CREDENTIALS


def test_both_redactors_print_the_same_line_for_every_row():
    """One reading, two languages: past hiding the secret, the two lines are the same."""
    for line, from_shell in zip(_ALL_ROWS, _launcher_scrub_lines(_ALL_ROWS), strict=True):
        assert from_shell.replace(_SHELL_MASK, "***@") == _python_scrub(line), line


def _generated_lines():
    """The lines nobody thought of, the same on every call: the seed is fixed, so a failure
    names a line that fails again.

    Short pieces glued at random make the lines of the first kind. The second kind are
    passwords on either side of the 256 reach, built from runs of 2-, 3- and 4-byte
    characters, which random gluing almost never builds. The debug bundle's masker is
    held to these lines too (tests/installer/engine/test_bundle.py).
    """
    rng = random.Random(184)
    pieces = ["https://", "://", "a", "B", "1", "12", ":", "/", "//", "@", " ", "\t", "-"]
    pieces += [".", "+", ",", "u:", "pw", "'", '"', "<", ">", "h.example", ":8080", "?", "é"]
    pieces += ["€", "😀", "\u3000", "é" * 64, "x" * 100]
    lines = ["".join(rng.choices(pieces, k=rng.randint(1, 16))) for _ in range(5000)]
    runs = ["é" * 40, "€" * 30, "😀" * 20, "x" * 50, "é", "x", "://", "/", ":", "@", " "]
    for _ in range(2000):
        password = "".join(rng.choices(runs, k=rng.randint(1, 10)))
        before = rng.choice(["", "x,", "a://b,"])
        user = rng.choice(["u", "", "me@x.example"])
        lines.append(f"{before}https://{user}:{password}@h.example/p")
    return lines


def test_both_redactors_print_the_same_line_for_generated_lines():
    """The table holds the shapes someone thought of; these (_generated_lines) are the ones
    nobody did.

    The launcher counts the 256 reach in bytes and runlog in characters
    (_LAUNCHER_COUNTS_BYTES), so there, and only on a line holding a non-ASCII character,
    the two may part, runlog hiding all the launcher hides and more. Every other line must
    come out the same. Some lines must part: if none do, the generator no longer reaches
    that class, or runlog has started counting bytes and hides less than it did.
    """
    lines = _generated_lines()
    parted = 0
    for line, from_shell in zip(lines, _launcher_scrub_lines(lines), strict=True):
        if from_shell.replace(_SHELL_MASK, "***@") == _python_scrub(line):
            continue
        parted += 1
        assert not line.isascii(), line
        assert _hides_all_the_launcher_hides(line, from_shell), line
    assert parted, "no generated line reached the launcher's byte count"


def test_the_shown_clone_url_is_masked_whatever_the_locale():
    """CLONE_URL_SHOWN runs sed under LC_ALL=C too: only an ASCII space ends the URL, and
    on BSD sed a byte that isn't UTF-8 can't fail the assignment under set -e (#184)."""
    env = {
        "PATH": "/usr/bin:/bin",
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
        "EMBEDDINGTON_CLONE_URL": "https://ci:CANARY\u3000CANARY@git.example/x.git",
    }
    prelude = "\n".join([_constants("CLONE_URL"), _url_constants(), _constants("CLONE_URL_SHOWN")])
    out = _bash([], 'printf "%s" "$CLONE_URL_SHOWN"', env=env, prelude=prelude)
    assert out == "https://***@git.example/x.git", out


def test_only_an_ascii_space_ends_a_url_whatever_the_locale():
    """Under a UTF-8 locale sed counts other spaces too (and BSD sed stops at a byte that
    isn't UTF-8), so redact_secrets runs sed under LC_ALL=C, and runlog reads ASCII."""
    line = "https://u:CANARY　CANARY@h.example/x"
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8"}
    (from_shell,) = _launcher_scrub_lines([line], env=env)
    assert "CANARY" not in from_shell, from_shell
    assert from_shell.replace(_SHELL_MASK, "***@") == _python_scrub(line)


# --- the state-dir ladder, implemented twice -------------------------------


@pytest.mark.parametrize(
    "env_extra",
    [
        {},
        {"XDG_DATA_HOME": "/xdg/data"},
        {"EMBEDDINGTON_HOME": "/explicit/state"},
        {"EMBEDDINGTON_HOME": "/explicit/state", "XDG_DATA_HOME": "/xdg/data"},
    ],
)
def test_bash_state_dir_matches_the_python_ladder(env_extra):
    """install.sh resolves the state directory in bash; consumer/state_paths.py resolves it
    in Python. Two implementations of one ladder drift silently — and a bootstrap looking
    in the wrong directory simply fails to find an install that is right there."""
    env = {"HOME": "/home/someone", "PATH": "/usr/bin:/bin", **env_extra}
    from_bash = _bash(["state_dir"], "state_dir", env=env)
    from_python = state_paths.resolve_state_dir(env, Path(env["HOME"]))
    assert from_bash == str(from_python)


# --- finding an existing install -------------------------------------------


_RECORDED = ["state_dir", "pointer_install_dir", "cron_install_dir", "recorded_install_dir"]


def _fake_clone(tmp_path, name="clone"):
    clone = tmp_path / name
    (clone / ".git").mkdir(parents=True)
    return clone


def test_reads_the_pointer_the_wizard_wrote(tmp_path):
    clone = _fake_clone(tmp_path)
    state = tmp_path / "state"
    state.mkdir()
    (state / "install_path").write_text(f"{clone}\n")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "EMBEDDINGTON_HOME": str(state)}
    assert _bash(_RECORDED, "recorded_install_dir", env=env) == str(clone)


def test_a_stale_pointer_is_ignored(tmp_path):
    """A clone that was deleted or moved must not become the default — the prompt would
    offer a path that no longer exists."""
    state = tmp_path / "state"
    state.mkdir()
    (state / "install_path").write_text(f"{tmp_path / 'gone'}\n")
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "EMBEDDINGTON_HOME": str(state)}
    assert _bash(_RECORDED, "recorded_install_dir", env=env) == ""


def test_falls_back_to_the_scheduler_entry(tmp_path):
    """Installs that predate the pointer have no breadcrumb — but the nightly job embeds
    the clone path in its own `cd`. This is what reaches users who are already stuck."""
    clone = _fake_clone(tmp_path)
    cron_line = (
        f"0 6 * * * cd {clone} && set -a && . consumer/.env && set +a && "
        ".venv/bin/embeddington-setup --yes >> $HOME/embeddington-update.log 2>&1"
    )
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "EMBEDDINGTON_HOME": str(tmp_path / "empty"),
    }
    out = _bash(
        _RECORDED,
        "recorded_install_dir",
        env=env,
        prelude=f"crontab() {{ printf '%s\\n' '{cron_line}'; }}",
    )
    assert out == str(clone)


def test_legacy_scheduler_entries_are_understood(tmp_path):
    """Older installs scheduled the data-only command; their line still names the clone."""
    clone = _fake_clone(tmp_path)
    cron_line = f"0 6 * * * cd {clone} && .venv/bin/embeddington-consume update"
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "EMBEDDINGTON_HOME": str(tmp_path / "empty"),
    }
    out = _bash(
        _RECORDED,
        "recorded_install_dir",
        env=env,
        prelude=f"crontab() {{ printf '%s\\n' '{cron_line}'; }}",
    )
    assert out == str(clone)


def test_a_path_containing_spaces_is_recovered(tmp_path):
    """An iCloud Drive install lives under "Mobile Documents" — a directory with a space in
    its name. Cutting the field at the first space truncated it, so the clone was not found
    and the prompt fell back to the default, which is how a second clone gets made."""
    clone = tmp_path / "Mobile Documents" / "com~apple~CloudDocs" / "embeddington"
    (clone / ".git").mkdir(parents=True)
    cron_line = (
        f"0 6 * * * cd {clone} && set -a && . consumer/.env && set +a && "
        ".venv/bin/embeddington-setup --yes"
    )
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "EMBEDDINGTON_HOME": str(tmp_path / "empty"),
    }
    out = _bash(
        _RECORDED,
        "recorded_install_dir",
        env=env,
        prelude=f"crontab() {{ printf '%s\\n' '{cron_line}'; }}",
    )
    assert out == str(clone)


def test_an_unrelated_crontab_is_not_mistaken_for_an_install(tmp_path):
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "EMBEDDINGTON_HOME": str(tmp_path / "empty"),
    }
    out = _bash(
        _RECORDED,
        "recorded_install_dir",
        env=env,
        prelude="crontab() { printf '%s\\n' '0 3 * * * cd /srv/other && ./backup.sh'; }",
    )
    assert out == ""


def test_no_crontab_binary_is_survivable(tmp_path):
    """`crontab` is absent on plenty of machines; that must not abort the installer."""
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "EMBEDDINGTON_HOME": str(tmp_path / "empty"),
    }
    out = _bash(
        _RECORDED,
        "recorded_install_dir",
        env=env,
        prelude="crontab() { return 127; }",
    )
    assert out == ""


# --- the macOS folders background jobs cannot read -------------------------

_DARWIN = "uname() { printf 'Darwin\\n'; }"


def _protected(path, prelude=_DARWIN, home="/Users/someone"):
    env = {"HOME": home, "PATH": "/usr/bin:/bin"}
    out = _bash(
        ["is_protected_macos_path"],
        f'if is_protected_macos_path "{path}"; then echo yes; else echo no; fi',
        env=env,
        prelude=prelude,
    )
    return out == "yes"


@pytest.mark.parametrize(
    "path",
    [
        "/Users/someone/Documents/embeddington",
        "/Users/someone/Desktop/embeddington",
        "/Users/someone/Downloads/embeddington",
        "/Users/someone/Library/Mobile Documents/com~apple~CloudDocs/embeddington",
        "/Users/someone/documents/embeddington",  # the default macOS filesystem folds case
    ],
)
def test_protected_folders_are_recognised(path):
    assert _protected(path)


@pytest.mark.parametrize(
    "path",
    [
        "/Users/someone/embeddington",
        "/Users/someone/code/embeddington",
        "/opt/embeddington",
        "/Users/someone/Documentation/embeddington",  # a prefix, not the folder
    ],
)
def test_ordinary_folders_are_left_alone(path):
    assert not _protected(path)


def test_a_protected_folder_is_only_ever_to_be_moved():
    """Full Disk Access isn't a way out: nobody can tell which program would need it."""
    lines = (Path(__file__).resolve().parents[1] / "install.sh").read_text().splitlines()
    assert not [line for line in lines if line.lstrip().startswith("say ") and "Full Disk" in line]


def test_the_check_is_macos_only():
    """Linux has no equivalent restriction; warning there would be noise."""
    assert not _protected(
        "/home/someone/Documents/embeddington",
        prelude="uname() { printf 'Linux\\n'; }",
        home="/home/someone",
    )


# --- the banner exists in two languages (issue: logo arrived last) ---------


def _installer_banner_lines():
    """The ASCII art install.sh prints, from its quoted heredoc."""
    body = re.search(r"cat <<'EMB_BANNER'\n(.*?)\nEMB_BANNER", _INSTALL_SH.read_text(), re.S)
    assert body, "install.sh no longer prints a banner heredoc"
    return [ln for ln in body.group(1).splitlines() if ln.strip()]


def _installer_quotes():
    """The quote list install.sh rotates through."""
    body = re.search(r"^QUOTES=\(\n(.*?)^\)", _INSTALL_SH.read_text(), re.S | re.M)
    assert body, "install.sh no longer defines QUOTES"
    return [ln.strip().strip('"') for ln in body.group(1).splitlines() if ln.strip()]


def test_the_bootstrap_banner_matches_the_wizard_banner():
    """install.sh runs before the clone exists, so it cannot read the art from the repo and
    has to carry its own copy. Two copies of one thing are only safe while a test says they
    agree."""
    from installer import ui

    assert _installer_banner_lines() == [ln for ln in ui.BANNER.splitlines() if ln.strip()]


def test_the_bootstrap_quotes_match_the_wizard_quotes():
    from installer import ui

    assert _installer_quotes() == list(ui.QUOTES)


def test_the_bootstrap_hands_the_wizard_a_do_not_repeat_flag():
    """Without this the logo prints twice in a single piped install."""
    text = _INSTALL_SH.read_text()
    assert "export EMBEDDINGTON_BANNER_SHOWN=1" in text
    assert text.index("export EMBEDDINGTON_BANNER_SHOWN=1") < text.index("exec .venv/bin/")


def test_the_banner_is_the_first_thing_the_script_does():
    """The whole point: a piped install used to show a bare prompt first and the logo only
    after the venv build, which is the slowest step in the run.

    Only the flags and the terminal check come before it: `--help`, a usage error and the
    no-terminal guidance must not print a logo, and with `--plan --json` the logo has to
    land on stderr, which means the streams are set up before it prints.
    """
    text = _INSTALL_SH.read_text()
    banner = text.index("\nshow_banner\n")
    assert text.index('\nparse_flags ${1+"$@"}\n') < banner
    assert text.index("\ncheck_terminal\n") < banner
    assert banner < text.index("\ncheck_prerequisites\n")
    assert banner < text.index("plan_mode; fi")
    assert banner < text.index("command -v git")
    assert banner < text.index("Checking prerequisites")


# --- the bootstrap journal: one log file, not two (#128) --------------------

_RUNLOG = _ROOT / "installer" / "runlog.py"


def _constants(*names):
    """The named top-level assignments, verbatim from install.sh.

    _extract() only lifts functions, and journal_append reads two module-level constants
    — unbound under `set -u`. Taking them from the real file keeps the test honest rather
    than restating values that could drift.
    """
    text = _INSTALL_SH.read_text()
    lines = []
    for name in names:
        found = re.search(rf"^{name}=.*$", text, re.M)
        assert found, f"install.sh no longer defines {name}"
        lines.append(found.group(0))
    return "\n".join(lines)


def _url_constants():
    """Every top-level URL_* assignment, verbatim and in order: URL_USERINFO is built
    from the others."""
    names = re.findall(r"^(URL_[A-Z_]+)=", _INSTALL_SH.read_text(), re.M)
    assert "URL_USERINFO" in names, "install.sh no longer defines URL_USERINFO"
    return _constants(*names)


def _journal_functions():
    """state_dir, redact_secrets and every journal_* function install.sh defines."""
    names = re.findall(r"^(journal_\w+)\(\) \{$", _INSTALL_SH.read_text(), re.M)
    assert "journal_append" in names, "install.sh no longer defines journal_append()"
    return ["state_dir", "redact_secrets", *names]


def _journal(script, env=None):
    """Run `script` with the journal functions from install.sh in scope."""
    return _bash(
        _journal_functions(),
        script,
        env=env,
        prelude="\n".join([_url_constants(), _constants("JOURNAL_MARKER", "JOURNAL_MAX_BYTES")]),
    )


def _env(state_dir, **extra):
    return {
        "HOME": "/home/someone",
        "PATH": "/usr/bin:/bin",
        "EMBEDDINGTON_HOME": str(state_dir),
        **extra,
    }


def test_session_marker_matches_the_python_journal():
    """install.sh appends to the same file installer/runlog.py writes, so the two must
    agree on the session header — otherwise a shared log stops reading as one timeline.
    Same class of duplication as the state-dir ladder above, pinned the same way."""
    from installer import runlog

    marker = re.search(r'^JOURNAL_MARKER="([^"]+)"', _INSTALL_SH.read_text(), re.M)
    assert marker, "install.sh no longer defines JOURNAL_MARKER"
    assert marker.group(1) == runlog.SESSION_MARKER


def test_journal_append_writes_into_the_state_dir(tmp_path):
    src = tmp_path / "boot.log"
    src.write_text("Successfully installed embeddington\n")
    out = _journal(
        f'journal_append "{src}" "python environment bootstrap"; cat "$(state_dir)/run.log"',
        env=_env(tmp_path / "state"),
    )
    assert "Successfully installed embeddington" in out
    assert "python environment bootstrap" in out


def test_journal_append_redacts_credentials_embedded_in_urls(tmp_path):
    """[CRITIC] run.log is documented as safe to share and users are told to send it. pip
    echoes its index URL on failure, and a corporate PIP_INDEX_URL routinely carries
    basic-auth — so this content cannot be appended raw. Must happen shell-side: the
    wizard's Python redaction does not exist yet at this point in the run."""
    src = tmp_path / "boot.log"
    src.write_text(
        "Looking in indexes: https://svc-account:hunter2@pypi.internal.example/simple\n"
        "ERROR: Could not find a version that satisfies the requirement\n"
    )
    out = _journal(
        f'journal_append "{src}" "bootstrap"; cat "$(state_dir)/run.log"',
        env=_env(tmp_path / "state"),
    )
    assert "hunter2" not in out
    assert "svc-account" not in out
    assert "REDACTED" in out
    assert "pypi.internal.example" in out  # the host still has to be diagnosable


def test_journal_append_redacts_a_token_only_userinfo(tmp_path):
    """A token with no user (`https://TOKEN@host`) is a credential too, as is a user part
    holding an @ of its own; neither may pass through into run.log."""
    src = tmp_path / "boot.log"
    src.write_text(
        "fatal: unable to access 'https://CANARYTOK@git.example/x.git/'\n"
        "Looking in indexes: https://me@corp.example:CANARYPW@pypi.example/simple\n"
        "Collecting pkg from git+https://github.com/org/repo@v1.0\n"
    )
    out = _journal(
        f'journal_append "{src}" "bootstrap"; cat "$(state_dir)/run.log"',
        env=_env(tmp_path / "state"),
    )
    assert "CANARYTOK" not in out and "CANARYPW" not in out
    assert "git.example/x.git" in out and "pypi.example/simple" in out
    assert "git+https://github.com/org/repo@v1.0" in out  # a ref in the path isn't a user


def test_journal_append_never_aborts_the_install(tmp_path):
    """install.sh runs under `set -euo pipefail`. An unwritable state dir must cost the
    journal, never the install — runlog.py's first rule, honoured on the shell side."""
    blocker = tmp_path / "state"
    blocker.write_text("i am a file, not a directory")
    src = tmp_path / "boot.log"
    src.write_text("whatever\n")
    assert _journal(f'journal_append "{src}" "x"; echo SURVIVED', env=_env(blocker)) == "SURVIVED"


def test_journal_append_bounds_what_it_writes(tmp_path):
    """A pathological pip failure must not evict the journal's history on its own."""
    src = tmp_path / "boot.log"
    src.write_text("".join(f"noise line {i}\n" for i in range(200_000)))
    out = _journal(
        f'journal_append "{src}" "bootstrap"; wc -c < "$(state_dir)/run.log"',
        env=_env(tmp_path / "state"),
    )
    assert int(out) < 400_000, out


def test_journal_append_redacts_before_it_trims(tmp_path):
    """The tail is cut by size, and a cut can land inside a URL. Cut first, what was kept
    could start at //u:password@host, with no scheme left for the redaction to find (#184).
    Redacted first, the credential is gone before anything is cut."""
    cap = int(re.search(r"^JOURNAL_MAX_BYTES=(\d+)$", _INSTALL_SH.read_text(), re.M).group(1))
    kept = "//u:CANARYPW@pypi.example/simple\n"
    kept += "noise\n" * ((cap - len(kept)) // len("noise\n"))
    kept += "x" * (cap - len(kept))
    assert len(kept) == cap  # a cut before redacting keeps exactly this: no scheme
    src = tmp_path / "boot.log"
    src.write_text("Looking in indexes: https:" + kept)
    out = _journal(
        f'journal_append "{src}" "bootstrap"; cat "$(state_dir)/run.log"',
        env=_env(tmp_path / "state"),
    )
    assert "CANARYPW" not in out
    assert "noise" in out


@pytest.mark.parametrize(
    "first", ["journal_session", 'journal_note "x"', 'journal_append /dev/null "x"']
)
def test_the_journal_is_created_owner_only(tmp_path, first):
    """People are told to send run.log. Made under the usual umask it was readable by
    everyone on the machine until the wizard tightened it; now it is 0600 before its first
    line lands, whichever helper writes first (#184)."""
    state = tmp_path / "state"
    _journal(f"umask 022\n{first}", env=_env(state))
    assert (state / "run.log").stat().st_mode & 0o777 == 0o600


def test_a_journal_an_older_run_left_readable_is_tightened(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    (state / "run.log").write_text("an older run\n")
    (state / "run.log").chmod(0o644)
    _journal('journal_note "x"', env=_env(state))
    assert (state / "run.log").stat().st_mode & 0o777 == 0o600
    assert "an older run" in (state / "run.log").read_text()


def test_the_clone_no_longer_collects_its_own_log_file():
    """The whole point of #128: one file to ask a user for, in a place that survives a
    re-clone. A stray `>> install.log` would quietly restore the second one.

    Comments are stripped first — the block explaining why the file went away naturally
    names it, and an assertion that forbids discussing the change is not a useful one.
    """
    code = "\n".join(
        line for line in _INSTALL_SH.read_text().splitlines() if not line.lstrip().startswith("#")
    )
    assert "install.log" not in code


def test_the_ensurepip_probe_reads_only_this_run(tmp_path):
    """Pre-existing bug this fixes: the old log was appended to across runs with `>>`, so
    the ensurepip grep matched a venv failure the user had already fixed months ago and
    misdiagnosed an unrelated pip error as a missing python3-venv."""
    text = _INSTALL_SH.read_text()
    assert re.search(r'grep -qi "ensurepip" "\$BOOTSTRAP_LOG"', text), text[-2000:]
    assert re.search(r'\} > "\$BOOTSTRAP_LOG" 2>&1', text), "bootstrap log must be truncated"


# --- recording which revision actually ran (#130) ---------------------------


def _revision(script, env=None):
    return _bash(
        ["clone_revision", *_journal_functions()],
        script,
        env=env,
        prelude="\n".join([_url_constants(), _constants("JOURNAL_MARKER", "JOURNAL_MAX_BYTES")]),
    )


def _repo(tmp_path, tag=None):
    """A real git repo, so clone_revision is exercised against git rather than a stub."""
    repo = tmp_path / "clone"
    repo.mkdir()
    env = {
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@e",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@e",
    }
    (repo / "f").write_text("x")
    for cmd in (["git", "init", "-q"], ["git", "add", "f"], ["git", "commit", "-qm", "c"]):
        subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True)
    if tag:
        subprocess.run(["git", "tag", tag], cwd=repo, env=env, check=True, capture_output=True)
    return repo


def test_clone_revision_reports_the_release_tag(tmp_path):
    repo = _repo(tmp_path, tag="v0.12.6")
    assert _revision(f'clone_revision "{repo}"', env=_env(tmp_path / "state")) == "v0.12.6"


def test_clone_revision_degrades_to_a_sha_then_to_unknown(tmp_path):
    """`--always` keeps an untagged clone diagnosable; a directory that isn't a repo at
    all must not abort the install under `set -e`."""
    untagged = _revision(f'clone_revision "{_repo(tmp_path)}"', env=_env(tmp_path / "state"))
    assert re.fullmatch(r"[0-9a-f]{7,40}", untagged), untagged
    assert _revision('clone_revision "/not/a/repo"', env=_env(tmp_path / "state")) == "unknown"


def test_the_revision_and_the_pull_outcome_are_both_recorded(tmp_path):
    """[CRITIC] The point of #130. A support report has to answer "what were they running?"
    on its own — this session established a user's clone was stale by diffing an error
    string against main, which worked but is not a method."""
    repo = _repo(tmp_path, tag="v0.11.0")
    out = _revision(
        f'journal_clone_state "{repo}" failed; cat "$(state_dir)/run.log"',
        env=_env(tmp_path / "state"),
    )
    assert "v0.11.0" in out
    assert "failed" in out


def test_journal_note_adds_a_line_without_starting_a_new_session(tmp_path):
    """One session header per run. journal_note is for lines inside it."""
    out = _revision(
        'journal_session; journal_note "one"; journal_note "two"; cat "$(state_dir)/run.log"',
        env=_env(tmp_path / "state"),
    )
    assert out.count("=== embeddington run") == 1, out
    assert "one" in out and "two" in out


def test_journal_note_masks_url_credentials_as_runlog_note_does(tmp_path):
    """journal_note writes the line runlog.note() would, so it masks a URL's userinfo
    too: nothing calls it with one today, and nothing should have to check (#184)."""
    out = _journal(
        'journal_note "clone https://ci:CANARYNOTE@git.example/x.git failed"\n'
        'cat "$(state_dir)/run.log"',
        env=_env(tmp_path / "state"),
    )
    assert "CANARYNOTE" not in out, out
    assert "clone https://***REDACTED***@git.example/x.git failed" in out


def test_journal_helpers_never_abort_the_install(tmp_path):
    blocker = tmp_path / "state"
    blocker.write_text("a file, not a directory")
    script = 'journal_session; journal_note "x"; journal_clone_state "/nope" ok; echo SURVIVED'
    assert _revision(script, env=_env(blocker)) == "SURVIVED"


def test_a_failed_pull_states_the_consequence_not_just_the_symptom():
    """The old text was `warning: git pull failed (local changes?) — continuing`, which
    says what happened and not what it means. Vocabulary matches
    update_record.code_is_stuck / cli._notice_if_stale rather than inventing a second way
    to say the same thing."""
    text = _INSTALL_SH.read_text()
    assert "git pull failed (local changes?)" not in text, "the old wording is still there"
    assert "could not pull new code" in text.lower()
    assert "git -C" in text and "status" in text


def test_an_outdated_clone_is_told_a_way_out_that_takes_new_files_along():
    """Without -u the new files that a stopped pull left stay, and git refuses again."""
    text = _INSTALL_SH.read_text()
    assert "git stash &&" not in text
    assert text.count("$(way_out ") == text.count("is probably outdated") == 4
    said = _bash(["way_out"], "way_out /my/clone", prelude='ANCHOR="troubleshooting.md#"')
    by_hand = "git fetch && git merge --ff-only --no-overwrite-ignore FETCH_HEAD"
    assert f"cd /my/clone && git stash push -u && {by_hand}, then re-run" in said
    assert "Your own edits and added files are then in git's stash" in said
    link = "troubleshooting.md#embeddington-doesnt-start-since-an-update-stopped-halfway"
    assert link in said


@pytest.mark.parametrize(
    "name",
    ["plain-1.0", "my dir", "it's", 'say "x"', "a\\b", "$HOME `x` & 100%s", "'", "jos\u00e9"],
)
def test_the_way_out_can_be_pasted(tmp_path, name):
    folder = tmp_path / name
    folder.mkdir()
    said = _bash(["way_out"], f"way_out {shlex.quote(str(folder))}", prelude='ANCHOR="#"')
    command = said.partition(" && ")[0]
    done = subprocess.run([_BASH, "-c", f"{command} && pwd"], capture_output=True, text=True)
    assert done.stdout == f"{folder}\n", done.stderr
    if name == "plain-1.0":
        assert command == f"cd {folder}"


def test_the_loud_warning_fires_only_on_the_failure_path():
    """Alarm fatigue would make it worthless exactly when it matters."""
    text = _INSTALL_SH.read_text()
    block = re.search(r"# --- Clone or refresh.*?^cd \"\$DIR\"", text, re.S | re.M)
    assert block, "the clone/refresh block moved"
    assert block.group(0).lower().count("could not pull new code") == 1


# --- the launcher: flags, uv, plan and answers modes (#176) -----------------
#
# These run extracted functions on a PATH that holds stubs plus a short list of harmless
# real tools, and nothing else. A missing stub fails as "command not found": it can never
# fall through to the real git, curl, uv or Python, so no test here reaches the network or
# writes the real HOME. None of them runs install.sh as a whole file.

_BASH = shutil.which("bash")
_TOOLS = ("cat", "chmod", "cp", "env", "grep", "head", "mkdir", "rm", "sed", "sh", "sort", "tr")
_PLAN_JSON = '{"schema": 1, "kind": "install-plan"}\n'
# The documented one-liner: the README's, usage()'s and the no-terminal guidance's.
_ONE_LINER = (
    "curl -fsSL https://raw.githubusercontent.com/whiffernet/embeddington/main/install.sh | bash"
)
_GUIDANCE = (
    "No terminal here, so I can't ask you anything. Pick one:\n"
    "\n"
    "  See what I'd do (changes nothing):\n"
    f"    {_ONE_LINER} -s -- --plan --json\n"
    "\n"
    "  Install with the recommended answers:\n"
    f"    {_ONE_LINER} -s -- --yes\n"
    "\n"
    "  AI assistants: https://raw.githubusercontent.com/whiffernet/embeddington/main/docs/agents.md\n"
)
_EMB_12_FIX = (
    "Install Python 3.12+ (or let the installer fetch it through uv: check your network to "
    "astral.sh)"
)
_LAUNCHER = (
    "usage",
    "usage_error",
    "parse_flags",
    "json_streams",
    "has_terminal",
    "check_terminal",
    "show_banner",
    "state_dir",
    "pointer_install_dir",
    "cron_install_dir",
    "recorded_install_dir",
    "gone_install_dir",
    "default_install_dir",
    "is_install",
    "ask_where_it_went",
    "note_gone_install",
    "finish_move",
    "expand_home",
    "installed_uv",
    "ensure_uv",
    "find_python",
    "check_prerequisites",
    "plan_env",
    "plan_mode",
    "ask_run_is_going",
    "run_is_going",
    "read_answers",
    "answers_dir",
    "install_folder",
    "hand_off",
    "way_out",
    "newest_code",
    "json_string",
    "json_error",
    "on_exit",
)

# Stand-ins for the outside world. Each logs how it was called to $STUB_LOG/<name>, and
# each writes where the real program would, given the same environment, so a variable the
# launcher forgets to set shows up as a file in the wrong place.
_GIT = r"""printf '%s\n' "$*" >> "$STUB_LOG/git"
case "$1" in
  ls-remote) ;;
  clone)
    for dest in "$@"; do :; done
    mkdir -p "$dest/.git" "$dest/installer"
    echo "git chatter on stdout"
    ;;
  -C)
    case "$3 $4" in
      "rev-parse --absolute-git-dir") echo "$2/.git" ;;
      fetch*) printf '0123abcd\t\tbranch main\n' > "$2/.git/FETCH_HEAD" ;;
      diff-*) ;;
      *) echo "git chatter on stdout" ;;
    esac
    ;;
  *) exit 1 ;;
esac
"""
_CURL = r"""printf '%s\n' "$*" >> "$STUB_LOG/curl"
cat "$STUB_DIR/uv-installer.sh"
"""
# astral.sh's installer reads the same two variables: UV_UNMANAGED_INSTALL picks the folder
# (and turns off profile edits), otherwise uv goes to ~/.local/bin and a profile is edited
# unless UV_NO_MODIFY_PATH=1.
_UV_INSTALLER = r"""printf 'UV_NO_MODIFY_PATH=%s UV_UNMANAGED_INSTALL=%s\n' \
  "${UV_NO_MODIFY_PATH:-}" "${UV_UNMANAGED_INSTALL:-}" >> "$STUB_LOG/uv-installer"
dest="${UV_UNMANAGED_INSTALL:-$HOME/.local/bin}"
mkdir -p "$dest"
cp "$STUB_DIR/uv" "$dest/uv"
chmod +x "$dest/uv"
if [ -z "${UV_UNMANAGED_INSTALL:-}" ] && [ "${UV_NO_MODIFY_PATH:-0}" != 1 ]; then
  echo 'export PATH="$HOME/.local/bin:$PATH"' >> "$HOME/.profile"
fi
echo "uv installer chatter on stdout"
"""
# uv's own defaults: Pythons under ~/.local/share/uv/python, a cache under ~/.cache/uv, and
# a python3.12 command in ~/.local/bin unless UV_PYTHON_INSTALL_BIN turns that off.
_UV = r"""printf '%s\n' "$*" >> "$STUB_LOG/uv"
pythons="${UV_PYTHON_INSTALL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/uv/python}"
python="$pythons/cpython-3.12/bin/python3.12"
case "$1 $2" in
  "python install")
    mkdir -p "${python%/*}" "${UV_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/uv}"
    cp "$STUB_DIR/python" "$python"
    chmod +x "$python"
    case "${UV_PYTHON_INSTALL_BIN:-1}" in
      0|false|no|off) ;;
      *)
        bindir="${UV_PYTHON_BIN_DIR:-${XDG_BIN_HOME:-$HOME/.local/bin}}"
        mkdir -p "$bindir"
        cp "$python" "$bindir/python3.12"
        ;;
    esac
    echo "uv chatter on stdout"
    ;;
  "python find") [ -x "$python" ] && printf '%s\n' "$python" ;;
  *) exit 2 ;;
esac
"""
# A Python 3.12 that passes the version check and can make a venv.
_PYTHON = r"""printf '%s\n' "$*" >> "$STUB_LOG/python"
case "$*" in
  *"-m venv"*)
    for venv in "$@"; do :; done
    mkdir -p "$venv/bin"
    cp "$STUB_DIR/venv-python" "$venv/bin/python"
    chmod +x "$venv/bin/python"
    echo "venv chatter on stdout"
    ;;
esac
"""
# The planning venv's python: pip (with pip's own cache default), and the engine's plan.
_VENV_PYTHON = r"""here="${0%/*}"
printf '%s | PYTHONPATH=%s\n' "$*" "${PYTHONPATH:-}" >> "$STUB_LOG/venv-python"
case "$*" in
  *"-c import rich") [ -e "$here/rich-installed" ] ;;
  *"-m pip install"*)
    mkdir -p "${PIP_CACHE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/pip}"
    : > "$here/rich-installed"
    echo "pip chatter on stdout"
    ;;
  *"-m installer.engine plan"*)
    echo "engine notes on stderr" >&2
    printf '{"schema": 1, "kind": "install-plan"}\n'
    ;;
  *) exit 2 ;;
esac
"""


def _one_liner(name):
    """A one-line shell function, verbatim from install.sh (`_extract` needs a body)."""
    found = re.search(rf"^{name}\(\)\s*\{{.*\}}$", _INSTALL_SH.read_text(), re.M)
    assert found, f"install.sh no longer defines {name}() on one line"
    return found.group(0)


def _quotes_block():
    found = re.search(r"^QUOTES=\(\n.*?^\)$", _INSTALL_SH.read_text(), re.S | re.M)
    assert found, "install.sh no longer defines QUOTES"
    return found.group(0)


def _preamble():
    """The script's first top-level lines, verbatim: flags, streams, terminal, banner."""
    found = re.search(
        r'^parse_flags \$\{1\+"\$@"\}$.*?^show_banner$', _INSTALL_SH.read_text(), re.S | re.M
    )
    assert found, "install.sh's top level no longer starts with parse_flags ... show_banner"
    return found.group(0)


def _script(path, body):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(0o755)


def _rig(tmp_path):
    """A HOME, a log folder, a stubs folder and a PATH of harmless tools, all in tmp_path."""
    rig = SimpleNamespace(
        root=tmp_path,
        home=tmp_path / "home",
        bin=tmp_path / "bin",
        log=tmp_path / "log",
        stubs=tmp_path / "stubs",
    )
    for folder in (rig.home, rig.bin, rig.log, rig.stubs):
        folder.mkdir(parents=True)
    for tool in _TOOLS:
        real = shutil.which(tool)
        assert real, f"these tests need {tool} on PATH"
        (rig.bin / tool).symlink_to(real)
    rig.cache = rig.home / ".cache" / "embeddington"
    rig.env = {
        "HOME": str(rig.home),
        "PATH": str(rig.bin),
        "XDG_CACHE_HOME": str(rig.home / ".cache"),
        "STUB_LOG": str(rig.log),
        "STUB_DIR": str(rig.stubs),
    }
    return rig


def _world(rig):
    """git, curl, uv and the Pythons uv fetches; no Python of its own on PATH."""
    _script(rig.bin / "git", _GIT)
    _script(rig.bin / "curl", _CURL)
    (rig.stubs / "uv-installer.sh").write_text(_UV_INSTALLER)
    _script(rig.stubs / "uv", _UV)
    _script(rig.stubs / "python", _PYTHON)
    _script(rig.stubs / "venv-python", _VENV_PYTHON)
    return rig


def _logged(rig, name):
    path = rig.log / name
    return path.read_text().splitlines() if path.exists() else []


def _launch(rig, script, *, env=None, cwd=None):
    """Run `script` with the launcher's functions in scope, under the script's own `set`.

    start_new_session leaves the shell without a controlling terminal, so /dev/tty can't
    be opened whoever runs the tests: the same as a piped install with no terminal.
    """
    prelude = "\n".join(
        [
            _one_liner("say"),
            _extract("fail"),
            _constants("ANCHOR", "CLONE_URL"),
            _url_constants(),
            _constants("CLONE_URL_SHOWN", "UV_VERSION", "CACHE", "ONE_LINER"),
            _quotes_block(),
            *(_extract(name) for name in _LAUNCHER),
        ]
    )
    return subprocess.run(
        [_BASH, "-c", f"set -euo pipefail\n{prelude}\n{script}"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**rig.env, **(env or {})},
        cwd=cwd or rig.root,
        start_new_session=True,
    )


def _flags(rig, *args, env=None):
    quoted = " ".join(shlex.quote(a) for a in args)
    return _launch(
        rig,
        f'parse_flags {quoted}\nprintf "%s|%s|%s|%s\\n" "$PLAN" "$JSON" "$YES" "$ANSWERS"',
        env=env,
    )


def _plan(rig, *, env=None):
    """The launcher's own top level for `--plan --json`, then plan mode."""
    return _launch(rig, f"set -- --plan --json\n{_preamble()}\nplan_mode", env=env)


def test_expand_home_is_defined_before_the_flags_are_parsed():
    """parse_flags calls expand_home, and the script runs top to bottom: the function has
    to exist before the top-level `parse_flags` line. The rig defines every function
    first, so only this text-order pin catches a definition that moved below it."""
    text = _INSTALL_SH.read_text()
    defined = re.search(r"^expand_home\(\) \{$", text, re.M)
    called = re.search(r'^parse_flags \$\{1\+"\$@"\}$', text, re.M)
    assert defined and called
    assert defined.start() < called.start()


def test_parse_flags_leaves_no_scratch_variable_behind(tmp_path):
    """The script's globals are its state; expanding --answers adds none (#184)."""
    rig = _rig(tmp_path)
    for answers in ("~/a.json", "~bob/a.json"):
        proc = _launch(
            rig,
            f"parse_flags --answers {shlex.quote(answers)}\n"
            'printf "%s|%s" "$ANSWERS" "${_expanded-unset}"',
        )
        assert proc.returncode == 0, proc.stderr
        expanded = answers.replace("~", rig.env["HOME"], 1) if answers[1] == "/" else answers
        assert proc.stdout == f"{expanded}|unset", proc.stdout


def test_expand_home_expands_only_your_own_home(tmp_path):
    """~ and ~/x are $HOME; ~bob/x used to come out as $HOMEbob/x (#184). Finding bob's
    home would take eval, so it is refused instead: nothing printed, status 1."""
    rig = _rig(tmp_path)
    home = rig.env["HOME"]
    for given, want in [("~", home), ("~/x", f"{home}/x"), ("/srv/x", "/srv/x"), ("x/~y", "x/~y")]:
        proc = _launch(rig, f"expand_home {shlex.quote(given)}")
        assert (proc.returncode, proc.stdout) == (0, want), given
    for given in ("~bob/x", "~bob"):
        proc = _launch(rig, f"expand_home {shlex.quote(given)}")
        assert (proc.returncode, proc.stdout) == (1, ""), given


def test_an_answers_file_in_another_users_home_is_refused(tmp_path):
    """The name is kept as typed, and the launcher stops with EMB-73, the code for an
    answers file it can't use, as the one document, before anything is cloned (#184)."""
    rig = _rig(tmp_path)
    assert _flags(rig, "--answers=~bob/a.json").stdout == "0|0||~bob/a.json\n"
    assert _flags(rig, "--answers", "~bob/a.json").stdout == "0|0||~bob/a.json\n"
    proc = _launch(
        rig,
        f"set -- --answers '~bob/a.json'\n{_preamble()}\n"
        f"PY={shlex.quote(sys.executable)}\nanswers_dir",
    )
    assert proc.returncode == 1, proc.stderr
    doc = _document(proc)
    _assert_error_document(doc, "install-result", "EMB-73")
    assert "~bob/a.json" in doc["error"]["summary"]
    assert "another user's home" in doc["error"]["summary"]
    assert "[EMB-73]" in proc.stderr


def test_install_folder_sets_dir_or_stops_with_emb_73(tmp_path):
    rig = _rig(tmp_path)
    home = rig.env["HOME"]
    for given, want in [("~", home), ("~/emb", f"{home}/emb"), ("/srv/emb", "/srv/emb")]:
        proc = _launch(rig, f'install_folder {shlex.quote(given)}\nprintf "%s" "$DIR"')
        assert (proc.returncode, proc.stdout) == (0, want), given
    proc = _launch(rig, "install_folder '~bob/emb'\necho NOT_REACHED")
    assert proc.returncode == 1
    assert "[EMB-73]" in proc.stderr and "~bob/emb" in proc.stderr
    assert "NOT_REACHED" not in proc.stdout


def test_every_install_folder_goes_through_install_folder():
    """plan_mode and the top level (the prompt's answer, EMBEDDINGTON_INSTALL_DIR) both
    take a folder that may start with ~. The top level can't run in the rig, so pin it."""
    text = _INSTALL_SH.read_text()
    assert not re.search(r"\$\(expand_home \"\$(DIR|DEFAULT_DIR)\"\)", text)
    assert re.search(r'^  install_folder "\$DEFAULT_DIR"$', text, re.M)
    assert re.search(r'^install_folder "\$DIR"$', text, re.M)


@pytest.mark.parametrize("folder", ["~bob/emb", "~bob"])
def test_an_install_folder_in_another_users_home_is_refused(tmp_path, folder):
    """EMBEDDINGTON_INSTALL_DIR=~bob/emb (quoted, so no shell expanded it) stops with
    EMB-73, the code an answers file gets for the same folder, before anything is fetched."""
    rig = _world(_rig(tmp_path))
    proc = _plan(rig, env={"EMBEDDINGTON_INSTALL_DIR": folder})
    assert proc.returncode == 1, proc.stderr
    doc = _document(proc)
    _assert_error_document(doc, "install-plan", "EMB-73")
    assert folder in doc["error"]["summary"]
    assert "another user's home" in doc["error"]["summary"]
    assert _logged(rig, "git") == [] and _logged(rig, "curl") == []


def test_the_usage_names_everything_plan_mode_downloads(tmp_path):
    """#33: plan mode "changes nothing" except its cache, and the help says what goes there."""
    text = _flags(_rig(tmp_path), "--help").stdout
    joined = " ".join(text.split())
    assert "the planning code and rich" in joined
    assert "~/.cache/embeddington" in joined


def test_flags_parse_and_unknown_flag_is_usage_exit_2(tmp_path):
    rig = _rig(tmp_path)
    assert _flags(rig, "--plan", "--json").stdout == "1|1||\n"
    assert _flags(rig, "--yes").stdout == "0|0|1|\n"
    assert _flags(rig, env={"EMBEDDINGTON_YES": "1"}).stdout == "0|0|1|\n"
    assert _flags(rig, "--answers", "/srv/a.json").stdout == "0|0||/srv/a.json\n"
    assert _flags(rig, "--answers=/srv/a.json", "--json").stdout == "0|1||/srv/a.json\n"
    # A relative path still names the same file after the launcher moves into the clone.
    assert _flags(rig, "--answers", "a.json").stdout == f"0|0||{tmp_path}/a.json\n"
    # No shell expands the ~ in --answers=~/a.json; the launcher does (#28).
    home = rig.env["HOME"]
    assert _flags(rig, "--answers=~/a.json").stdout == f"0|0||{home}/a.json\n"
    assert _flags(rig, "--answers", "~/a.json").stdout == f"0|0||{home}/a.json\n"

    for bad in (["--bogus"], ["--yes", "extra"], ["--answers"], ["--answers", "--yes"]):
        proc = _flags(rig, *bad)
        assert proc.returncode == 2, (bad, proc.stdout, proc.stderr)
        assert proc.stdout == ""
        assert "Usage:" in proc.stderr
    assert "--bogus" in _flags(rig, "--bogus").stderr

    helped = _flags(rig, "--help")
    assert helped.returncode == 0
    assert helped.stdout.startswith("Usage:")
    for flag in ("--plan --json", "--answers FILE", "--yes", "--help"):
        assert flag in helped.stdout
    assert "ties the room together" not in helped.stdout + helped.stderr  # no logo


def test_plan_without_json_is_usage(tmp_path):
    rig = _rig(tmp_path)
    proc = _flags(rig, "--plan")
    assert proc.returncode == 2
    assert "--plan --json" in proc.stderr
    assert "Usage:" in proc.stderr
    # --json on its own has nothing to describe: it goes with --plan or --answers.
    alone = _flags(rig, "--json")
    assert alone.returncode == 2
    assert "Usage:" in alone.stderr


def test_no_tty_no_flags_prints_the_two_commands_and_exits_2(tmp_path):
    rig = _rig(tmp_path)
    proc = _launch(rig, f"set --\n{_preamble()}\necho REACHED")
    assert proc.returncode == 2, proc.stderr
    assert proc.stdout == ""
    assert proc.stderr == _GUIDANCE  # exactly this, and no logo before it
    # Each command is a whole line of its own, so copying the line copies the command.
    commands = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip().startswith("curl ")]
    assert commands == [f"{_ONE_LINER} -s -- --plan --json", f"{_ONE_LINER} -s -- --yes"]


def test_the_troubleshooting_guide_quotes_the_guidance_exactly(tmp_path):
    guide = (_ROOT / "docs/troubleshooting.md").read_text(encoding="utf-8")
    section = guide.split('<a id="emb-10"></a>', 1)[1].split("<a id=", 1)[0]
    quoted = re.search(r"```text\n(.*?)```", section, re.S)
    assert quoted, "the EMB-10 section no longer quotes the guidance"
    proc = _launch(_rig(tmp_path), f"set --\n{_preamble()}")
    assert proc.returncode == 2
    assert quoted.group(1) == proc.stderr


def test_the_one_liner_is_the_documented_one(tmp_path):
    """The guidance, `--help` and the README all name the same command."""
    helped = _flags(_rig(tmp_path), "--help")
    assert helped.stdout.splitlines()[0] == f"Usage: {_ONE_LINER} -s -- [options]"
    assert _ONE_LINER in (_ROOT / "README.md").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "args, env",
    [
        (["--yes"], {}),
        ([], {"EMBEDDINGTON_YES": "1"}),
        (["--plan", "--json"], {}),
        (["--answers", "a.json"], {}),
    ],
)
def test_no_tty_with_an_unattended_flag_carries_on(tmp_path, args, env):
    rig = _rig(tmp_path)
    quoted = " ".join(shlex.quote(a) for a in args)
    proc = _launch(
        rig,
        f'set -- {quoted}\n{_preamble()}\necho "REACHED interactive=$INTERACTIVE" >&2',
        env=env,
    )
    assert proc.returncode == 0, proc.stderr
    assert "REACHED interactive=0" in proc.stderr
    assert "No terminal here" not in proc.stderr


def test_python_fast_path_skips_uv(tmp_path):
    rig = _rig(tmp_path)
    _script(rig.bin / "python3.12", "exit 0\n")  # passes the version check
    _script(rig.bin / "curl", 'printf "%s\\n" "$*" >> "$STUB_LOG/curl"; exit 1\n')
    proc = _launch(rig, 'PLAN=0\nfind_python\nprintf "%s\\n" "$PY"')
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[-1] == "python3.12"
    assert _logged(rig, "curl") == []


def test_a_python_that_is_too_old_is_passed_over(tmp_path):
    rig = _world(_rig(tmp_path))
    _script(rig.bin / "python3", "exit 1\n")  # answers the version check with "too old"
    proc = _launch(rig, 'PLAN=0\nfind_python\nprintf "%s\\n" "$PY"')
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines()[-1].endswith("/uv/python/cpython-3.12/bin/python3.12")


def test_uv_install_never_edits_profiles(tmp_path):
    """Installing: uv lands in ~/.local/bin with UV_NO_MODIFY_PATH=1, Python 3.12 in uv's
    own folder (so the venv's base outlives a cache cleanup), and no profile is touched."""
    rig = _world(_rig(tmp_path / "install"))
    proc = _launch(rig, 'PLAN=0\nfind_python\nprintf "%s\\n" "$PY"')
    assert proc.returncode == 0, proc.stderr
    assert _logged(rig, "curl") == ["-LsSf https://astral.sh/uv/0.13.13/install.sh"]
    assert _logged(rig, "uv-installer") == ["UV_NO_MODIFY_PATH=1 UV_UNMANAGED_INSTALL="]
    assert _logged(rig, "uv") == ["python install 3.12", "python find 3.12"]
    managed = rig.home / ".local/share/uv/python/cpython-3.12/bin/python3.12"
    assert proc.stdout.splitlines()[-1] == str(managed)
    for profile in (".profile", ".bashrc", ".bash_profile", ".zshrc", ".zprofile", ".zshenv"):
        assert not (rig.home / profile).exists(), profile
    assert not (rig.home / ".config/fish").exists()
    # uv also drops a python3.12 command into ~/.local/bin by default; nobody asked for it.
    assert sorted(p.name for p in (rig.home / ".local/bin").iterdir()) == ["uv"]

    # Planning: the same download, but uv goes into the cache instead.
    rig = _world(_rig(tmp_path / "plan"))
    proc = _launch(rig, 'PLAN=1\nplan_env\nfind_python\nprintf "%s\\n" "$PY"')
    assert proc.returncode == 0, proc.stderr
    assert _logged(rig, "uv-installer") == [
        f"UV_NO_MODIFY_PATH=1 UV_UNMANAGED_INSTALL={rig.cache}/uv"
    ]
    assert proc.stdout.splitlines()[-1].startswith(f"{rig.cache}/")
    assert not (rig.home / ".profile").exists()


def test_a_uv_already_on_the_machine_is_used_not_downloaded(tmp_path):
    rig = _world(_rig(tmp_path))
    _script(rig.home / ".local/bin/uv", _UV)
    proc = _launch(rig, 'PLAN=0\nfind_python\nprintf "%s\\n" "$PY"')
    assert proc.returncode == 0, proc.stderr
    assert _logged(rig, "curl") == []
    assert _logged(rig, "uv") == ["python install 3.12", "python find 3.12"]


def test_no_python_and_no_uv_is_emb_12_with_the_uv_fix(tmp_path):
    rig = _rig(tmp_path)
    _script(rig.bin / "git", _GIT)
    _script(rig.bin / "curl", "exit 6\n")  # couldn't resolve host
    proc = _launch(rig, "PLAN=0\ncheck_prerequisites")
    assert proc.returncode == 1
    assert "[EMB-12]" in proc.stderr
    assert f"Fix: {_EMB_12_FIX}" in proc.stderr
    assert "#emb-12" in proc.stderr


def test_plan_mode_writes_nothing_outside_cache(tmp_path):
    """HOME is a tmp dir. After a plan run that had to fetch uv, a Python and the planning
    code, the only thing in it is $XDG_CACHE_HOME/embeddington: not uv's own Python folder
    or cache, not a python3.12 in ~/.local/bin, not pip's cache, not the state dir."""
    rig = _world(_rig(tmp_path))
    proc = _plan(rig)
    assert proc.returncode == 0, proc.stderr

    def inside(path):
        return path == rig.cache or rig.cache in path.parents or path in rig.cache.parents

    outside = sorted(str(p.relative_to(rig.home)) for p in rig.home.rglob("*") if not inside(p))
    assert outside == []
    assert not (rig.home / ".local/share/uv").exists()
    assert not (rig.home / ".cache/uv").exists()
    # ... and it really did go the long way round, all of it into the cache.
    assert (rig.cache / "uv/uv").is_file()
    assert (rig.cache / "uv-python").is_dir()
    assert (rig.cache / "plan-src/.git").is_dir()
    assert (rig.cache / "plan-venv/bin/python").is_file()
    engine = [line for line in _logged(rig, "venv-python") if "installer.engine" in line]
    assert engine == [
        f"-P -m installer.engine plan --json --launcher | "
        f"PYTHONPATH={rig.cache}/plan-src:{rig.cache}/plan-src/src"
    ]


def test_plan_mode_imports_nothing_from_the_folder_it_was_run_in(tmp_path):
    """Plan mode runs wherever the user is, and `python -c` and `-m` look there first."""
    rig = _world(_rig(tmp_path))
    for _ in range(2):  # the second run finds the environment and asks it for rich
        assert _plan(rig).returncode == 0
    calls = _logged(rig, "python") + _logged(rig, "venv-python")
    # The version check imports only sys, which is built in and can't be shadowed.
    calls = [call for call in calls if not call.startswith("-c import sys;")]
    assert len(calls) == 5, "venv, pip, the engine, then import rich and the engine"
    assert [call for call in calls if not call.startswith("-P ")] == []


def test_plan_mode_stdout_is_only_json(tmp_path):
    """The banner, the notes, and whatever git, uv, venv and pip print all go to stderr;
    stdout carries the plan document and nothing else."""
    rig = _world(_rig(tmp_path))
    proc = _plan(rig)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == _PLAN_JSON
    assert json.loads(proc.stdout)["kind"] == "install-plan"
    assert "ties the room together" in proc.stderr  # moved, not lost
    for chatter in ("git chatter", "uv chatter", "venv chatter", "pip chatter"):
        assert chatter in proc.stderr, chatter


def test_plan_mode_reuses_what_an_earlier_plan_fetched(tmp_path):
    rig = _world(_rig(tmp_path))
    assert _plan(rig).returncode == 0
    for name in ("curl", "uv", "git", "python", "venv-python"):
        (rig.log / name).unlink(missing_ok=True)
    again = _plan(rig)
    assert again.returncode == 0, again.stderr
    assert again.stdout == _PLAN_JSON
    assert _logged(rig, "curl") == []  # the cached uv is used
    assert [ln for ln in _logged(rig, "git") if ln.startswith("clone")] == []  # refreshed
    assert not [ln for ln in _logged(rig, "venv-python") if "pip install" in ln]


def test_plan_mode_asks_an_existing_install_for_its_plan(tmp_path):
    rig = _rig(tmp_path)
    clone = rig.home / "embeddington"
    (clone / ".git").mkdir(parents=True)
    (clone / "installer/engine").mkdir(parents=True)
    (clone / "installer/engine/plan.py").write_text("")
    _script(clone / ".venv/bin/python", "exit 0\n")
    _script(
        clone / ".venv/bin/embeddington",
        'printf "%s\\n" "$*" >> "$STUB_LOG/embeddington"\n'
        "echo 'notes from the clone' >&2\n"
        'printf \'{"schema": 1, "kind": "install-plan"}\\n\'\n',
    )
    proc = _plan(rig)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == _PLAN_JSON
    assert _logged(rig, "embeddington") == ["install --plan --json"]
    assert not (rig.home / ".cache").exists()  # nothing fetched: no git, curl or uv needed


@pytest.mark.parametrize("broken", ["older than the engine", "venv lost its python"])
def test_plan_mode_skips_an_install_that_cant_plan(tmp_path, broken):
    """An install made before the engine has an `embeddington` with no `install` verb:
    asked for a plan, it fails with a usage error (exit 2) and prints nothing on stdout.
    One whose venv lost its Python can't be started at all. Either way the launcher plans
    from the cache instead, and the caller still gets one plan document."""
    rig = _world(_rig(tmp_path))
    clone = rig.home / "embeddington"
    (clone / ".git").mkdir(parents=True)
    command = clone / ".venv/bin/embeddington"
    if broken == "older than the engine":
        _script(clone / ".venv/bin/python", "exit 0\n")
        _script(
            command,
            'printf "%s\\n" "$*" >> "$STUB_LOG/embeddington"\n'
            "echo \"embeddington: error: invalid choice: 'install'\" >&2\n"
            "exit 2\n",
        )
    else:
        (clone / "installer/engine").mkdir(parents=True)
        (clone / "installer/engine/plan.py").write_text("")
        (clone / ".venv/bin").mkdir(parents=True)
        (clone / ".venv/bin/python").symlink_to(tmp_path / "a-python-since-removed")
        command.write_text(f"#!{clone}/.venv/bin/python\n")  # how pip writes the command
        command.chmod(0o755)
    proc = _plan(rig)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == _PLAN_JSON
    assert _logged(rig, "embeddington") == []
    engine = [line for line in _logged(rig, "venv-python") if "installer.engine" in line]
    assert engine == [
        f"-P -m installer.engine plan --json --launcher | "
        f"PYTHONPATH={rig.cache}/plan-src:{rig.cache}/plan-src/src"
    ]


def test_plan_mode_asks_about_a_chosen_folder(tmp_path):
    rig = _world(_rig(tmp_path))
    proc = _plan(rig, env={"EMBEDDINGTON_INSTALL_DIR": "/srv/emb"})
    assert proc.returncode == 0, proc.stderr
    engine = [line for line in _logged(rig, "venv-python") if "installer.engine" in line]
    assert engine[0].startswith(
        "-P -m installer.engine plan --json --launcher --install-dir /srv/emb |"
    )


def _answers(rig, content):
    path = rig.root / "answers.json"
    if content is not None:
        path.write_text(content)
    return _launch(
        rig,
        f'PY={shlex.quote(sys.executable)}\nANSWERS="{path}"\nanswers_dir\n'
        'printf "dir=%s\\n" "$ANSWERS_DIR"',
    )


def test_answers_file_names_the_install_dir(tmp_path):
    rig = _rig(tmp_path)
    given = _answers(rig, '{"install_dir": " ~/emb ", "runtime": "use"}')
    assert given.returncode == 0, given.stderr
    assert given.stdout.splitlines()[-1] == "dir=~/emb"
    for folder in ("~", "/srv/emb"):
        named = _answers(rig, json.dumps({"install_dir": folder}))
        assert named.returncode == 0, named.stderr
        assert named.stdout.splitlines()[-1] == f"dir={folder}"
    unnamed = _answers(rig, '{"runtime": "use"}')
    assert unnamed.returncode == 0, unnamed.stderr
    assert unnamed.stdout.splitlines()[-1] == "dir="


@pytest.mark.parametrize(
    "content, says",
    [
        (None, "Couldn't read the answers file"),
        ("not json", "isn't valid JSON"),
        ("[1, 2]", "isn't one JSON object of text answers"),
        ('{"install_dir": 7}', "isn't one JSON object of text answers"),
        ('{"install_dir": "  "}', "The answer to install_dir is empty"),
        ('{"install_dir": "emb"}', "must be a full folder path"),
        ('{"install_dir": "./emb"}', "must be a full folder path"),
        ('{"install_dir": "~bob/emb"}', "must be a full folder path"),
    ],
)
def test_an_unusable_answers_file_stops_before_anything_is_cloned(tmp_path, content, says):
    """Same code as the engine gives the same file (EMB-73), and it stops here: carrying
    on would clone into the default folder before the engine could object."""
    rig = _rig(tmp_path)
    proc = _answers(rig, content)
    assert proc.returncode == 1
    assert "[EMB-73]" in proc.stderr
    assert says in proc.stderr


def _current_clone(clone):
    """A clone new enough to take answers: it has the engine's plan module."""
    plan_py = clone / "installer" / "engine" / "plan.py"
    plan_py.parent.mkdir(parents=True, exist_ok=True)
    plan_py.write_text("")


def test_answers_mode_hands_the_file_to_embeddington_install(tmp_path):
    rig = _rig(tmp_path)
    clone = tmp_path / "clone"
    _current_clone(clone)
    _script(
        clone / ".venv/bin/embeddington",
        'printf "%s | %s\\n" "$*" "${EMBEDDINGTON_BANNER_SHOWN:-}" >> "$STUB_LOG/embeddington"\n'
        'printf \'{"schema": 1, "kind": "install-result"}\\n\'\n',
    )
    proc = _launch(rig, f'set -- --answers a.json\n{_preamble()}\ncd "{clone}"\nhand_off')
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == '{"schema": 1, "kind": "install-result"}\n'
    assert "ties the room together" in proc.stderr
    assert _logged(rig, "embeddington") == [f"install --answers {tmp_path}/a.json --json | 1"]


def test_answers_mode_refuses_a_clone_too_old_to_take_answers(tmp_path):
    """M-2 (R54-style): a clone whose pull failed can be older than the engine. Its
    `embeddington` would reject --answers with a usage error and print no document, so the
    launcher stops first with EMB-14, as the one document."""
    rig = _rig(tmp_path)
    clone = tmp_path / "clone"
    _script(
        clone / ".venv/bin/embeddington",
        'printf "%s\\n" "$*" >> "$STUB_LOG/embeddington"\n'
        'printf "usage: embeddington\\n" >&2\nexit 2\n',
    )
    proc = _launch(rig, f'set -- --answers a.json\n{_preamble()}\ncd "{clone}"\nhand_off')
    assert proc.returncode == 1, proc.stderr
    doc = _document(proc)
    _assert_error_document(doc, "install-result", "EMB-14")
    assert "too old" in doc["error"]["summary"] and str(clone) in doc["error"]["summary"]
    assert "[EMB-14]" in proc.stderr
    assert _logged(rig, "embeddington") == []  # never handed the file


# --- --answers FILE --background: start the install and come back (issue 212) ------


@pytest.mark.parametrize(
    "args",
    [
        ["--background"],
        ["--background", "--yes"],
        ["--background", "--json"],
        ["--background", "--plan", "--json"],
        ["--background", "--plan", "--json", "--answers", "a.json"],
    ],
    ids=["alone", "with-yes", "with-json", "with-plan", "with-plan-and-answers"],
)
def test_background_goes_with_answers_only(tmp_path, args):
    proc = _flags(_rig(tmp_path), *args)
    assert proc.returncode == 2, proc.stderr
    assert proc.stdout == ""
    assert proc.stderr.startswith("install.sh: --background goes with --answers FILE")
    assert "Usage:" in proc.stderr


def test_background_is_listed_in_the_help(tmp_path):
    helped = _flags(_rig(tmp_path), "--help")
    assert "\n  --background     With --answers" in helped.stdout
    header = _INSTALL_SH.read_text().split("set -euo pipefail")[0]
    assert "--background" in header


def test_background_hands_the_file_to_embeddington_install(tmp_path):
    rig = _rig(tmp_path)
    clone = tmp_path / "clone"
    _current_clone(clone)
    (clone / "installer" / "background.py").write_text("")
    _script(
        clone / ".venv/bin/embeddington",
        'printf "%s\\n" "$*" >> "$STUB_LOG/embeddington"\n'
        'printf \'{"schema": 1, "kind": "run-started"}\\n\'\n',
    )
    proc = _launch(
        rig, f'set -- --answers a.json --background\n{_preamble()}\ncd "{clone}"\nhand_off'
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == '{"schema": 1, "kind": "run-started"}\n'
    assert _logged(rig, "embeddington") == [
        f"install --answers {tmp_path}/a.json --background --json"
    ]


@pytest.mark.parametrize("has_engine", [True, False], ids=["no-background", "no-engine-either"])
def test_a_clone_too_old_for_the_background_is_refused(tmp_path, has_engine):
    rig = _rig(tmp_path)
    clone = tmp_path / "clone"
    if has_engine:
        _current_clone(clone)
    _script(clone / ".venv/bin/embeddington", 'printf "%s\\n" "$*" >> "$STUB_LOG/embeddington"\n')
    proc = _launch(
        rig, f'set -- --answers a.json --background\n{_preamble()}\ncd "{clone}"\nhand_off'
    )
    assert proc.returncode == 1, proc.stderr
    doc = _document(proc)
    _assert_error_document(doc, "install-result", "EMB-14")
    summary = doc["error"]["summary"]
    assert "too old to install in the background" in summary and str(clone) in summary
    assert "[EMB-14]" in proc.stderr
    assert _logged(rig, "embeddington") == []


# The second start is run as the whole script, so where it asks is tested too. The clone's
# code is this checkout's; git, pip and venv are stand-ins that log, and `embeddington` is
# one that only says what `background.going` says, so nothing can be installed.
_SAYS_WHAT_IS_GOING = (
    "import json, os, pathlib; from consumer import state_paths; "
    "from installer import background; "
    "state = state_paths.resolve_state_dir(os.environ, pathlib.Path.home()); "
    'print(json.dumps(background.going(state) or {"already_running": False}))'
)


def _second_start_rig(tmp_path, *, venv=True, code=True, ask_says=None):
    rig = _rig(tmp_path)
    for tool in ("date", "ls", "mktemp", "tail"):
        (rig.bin / tool).symlink_to(shutil.which(tool))
    _script(rig.bin / "uname", "echo Linux\n")
    _script(rig.bin / "git", _GIT)
    python = shlex.quote(sys.executable)
    # An old clone's ask runs with -S: this interpreter's own editable install would
    # otherwise hand it the newer installer/background.py that the clone lacks.
    ask = python if code else f"{python} -S"
    _script(
        rig.stubs / "venv-python",
        'case "$*" in\n  *"-m pip"*) printf "%s\\n" "$*" >> "$STUB_LOG/pip" ;;\n'
        + (f"  *) {ask_says} ;;\n" if ask_says else f'  *) exec {ask} "$@" ;;\n')
        + "esac\n",
    )
    _script(
        rig.stubs / "embeddington",
        'printf "%s\\n" "$*" >> "$STUB_LOG/embeddington"\n'
        'printf "[%s]\\n" "${PYTHONPATH:-}" >> "$STUB_LOG/pythonpath"\n'
        f"PYTHONPATH={shlex.quote(str(_ROOT))} exec {python} -P -c "
        f"{shlex.quote(_SAYS_WHAT_IS_GOING)}\n",
    )
    make_venv = (
        'mkdir -p .venv/bin\ncp "$STUB_DIR/venv-python" .venv/bin/python\n'
        'cp "$STUB_DIR/embeddington" .venv/bin/embeddington\n'
        'cp "$STUB_DIR/embeddington" .venv/bin/embeddington-setup\n'
    )
    _script(
        rig.bin / "python3.12",
        'case "$*" in\n  *"-m venv"*)\n'
        f'    printf "%s\\n" "$*" >> "$STUB_LOG/venv"\n{make_venv}    ;;\n'
        f'  *) exec {python} "$@" ;;\nesac\n',
    )
    rig.clone = rig.home / "embeddington"
    (rig.clone / ".git").mkdir(parents=True)
    if code:
        for name in ("installer", "consumer", "src"):
            (rig.clone / name).symlink_to(_ROOT / name)
    else:  # an old clone: an installer package with no background in it
        (rig.clone / "consumer").symlink_to(_ROOT / "consumer")
        (rig.clone / "installer").mkdir()
        (rig.clone / "installer" / "__init__.py").write_text("")
    if venv:
        subprocess.run([_BASH, "-c", make_venv], cwd=rig.clone, env=rig.env, check=True)
    (tmp_path / "answers.json").write_text("{}")
    return rig


def _whole(rig, *args, env=None):
    """The whole of install.sh, in the rig's HOME, with no terminal."""
    return subprocess.run(
        [_BASH, str(_INSTALL_SH), "--answers", "answers.json", *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**rig.env, **(env or {})},
        cwd=rig.root,
        start_new_session=True,
        timeout=120,
    )


_HOLD = (
    "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_RDWR); "
    "fcntl.flock(fd, fcntl.LOCK_EX); print('held', flush=True); sys.stdin.read()"
)


def _run_lock(state):
    """What a background run leaves in ``state``: its description, in its lock file."""
    lock = state / "background" / "run.lock"
    lock.parent.mkdir(parents=True)
    lock.write_text('{"flow": "install", "started_at": "2026-12-05T12:00:00+00:00"}')
    return lock


@contextlib.contextmanager
def _a_run_going(state):
    """A process of its own holding the run's lock, as a background run does."""
    holder = subprocess.Popen(
        [sys.executable, "-c", _HOLD, str(_run_lock(state))],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout.readline() == "held\n"
        yield
    finally:
        holder.stdin.close()
        holder.wait(30)


def _pulled(rig):
    return any(" merge --ff-only " in line for line in _logged(rig, "git"))


def _answered_at_once(rig, proc, state):
    """The launcher's own answer: the run-started document, and nothing else done."""
    own = shlex.quote(str(Path(sys.executable).with_name("embeddington")))
    doc = {
        "schema": 1,
        "kind": "run-started",
        "flow": "install",
        "already_running": True,
        "log": str(state / "run.log"),
        "check_with": f"{own} status --json",
    }
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == json.dumps(doc, indent=2) + "\n"
    assert not _pulled(rig)
    assert _logged(rig, "venv") == [] and _logged(rig, "pip") == []
    assert _logged(rig, "embeddington") == []  # not handed over
    assert f"I'm leaving {rig.clone} as it is." in proc.stderr
    assert "Traceback" not in proc.stderr


@pytest.mark.parametrize(
    "variable", [None, "EMBEDDINGTON_HOME", "XDG_DATA_HOME"], ids=["default", "own", "xdg"]
)
def test_a_second_start_leaves_the_running_install_alone(tmp_path, variable):
    rig = _second_start_rig(tmp_path)
    state = rig.home / ".local" / "share" / "embeddington"
    env = {}
    if variable:
        env = {variable: str(tmp_path / "elsewhere")}
        state = tmp_path / "elsewhere"
        if variable == "XDG_DATA_HOME":
            state = state / "embeddington"
    with _a_run_going(state):
        proc = _whole(rig, "--background", env=env)
    _answered_at_once(rig, proc, state)


@pytest.mark.parametrize("script", ["stale", "missing"])
def test_a_second_start_needs_no_embeddington_script(tmp_path, script):
    """A moved folder's script names the old Python; an update's pip removes it a moment."""
    rig = _second_start_rig(tmp_path)
    own = rig.clone / ".venv" / "bin" / "embeddington"
    own.unlink()
    if script == "stale":
        _script(own, "")
        own.write_text("#!/nonexistent/.venv/bin/python\n")
    state = rig.home / ".local" / "share" / "embeddington"
    with _a_run_going(state):
        proc = _whole(rig, "--background")
    _answered_at_once(rig, proc, state)


@pytest.mark.parametrize("how", ["--answers", "plain"])
def test_beside_a_run_in_a_terminal_the_launcher_stops_and_touches_nothing(tmp_path, how):
    rig = _second_start_rig(tmp_path)
    state = rig.home / ".local" / "share" / "embeddington"
    lock = _run_lock(state)
    lock.rename(lock.with_name("terminal.lock"))
    holder = _HOLD, str(lock.with_name("terminal.lock"))
    with subprocess.Popen(
        [sys.executable, "-c", *holder], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as run:
        assert run.stdout.readline() == "held\n"
        proc = _whole(rig, "--background") if how == "--answers" else _plain_install(rig, "--yes")
        run.stdin.close()
    said = proc.stdout + proc.stderr
    assert proc.returncode == 1 and "[EMB-94]" in said and "already running" in said
    assert "Ctrl-C" in said and "stop --background" not in said and "Traceback" not in said
    if how == "--answers":
        assert json.loads(proc.stdout)["error"]["code"] == "EMB-94"
    assert not _pulled(rig)
    assert _logged(rig, "venv") == _logged(rig, "pip") == _logged(rig, "embeddington") == []


def test_the_question_imports_nothing_from_the_folder_it_was_run_in(tmp_path):
    rig = _second_start_rig(tmp_path)
    (rig.root / "consumer").mkdir()
    (rig.root / "consumer" / "__init__.py").write_text(
        'open(__file__ + ".imported", "w").close()\n'
    )
    state = rig.home / ".local" / "share" / "embeddington"
    with _a_run_going(state):
        proc = _whole(rig, "--background")
    assert not (rig.root / "consumer" / "__init__.py.imported").exists()
    _answered_at_once(rig, proc, state)


def test_the_clones_own_code_answers_whether_a_run_is_going(tmp_path):
    """Its installer/background.py here is one that says yes with no lock anywhere."""
    rig = _second_start_rig(tmp_path, code=False)
    (rig.clone / "installer" / "background.py").write_text(
        "def going(state_dir):\n"
        '    return {"schema": 1, "kind": "run-started", "flow": "from the clone"}\n'
    )
    (rig.clone / "installer" / "engine").mkdir()
    shutil.copy(_ROOT / "installer" / "engine" / "jsonout.py", rig.clone / "installer" / "engine")
    proc = _whole(rig, "--background")
    assert proc.returncode == 0, proc.stderr
    assert _document(proc)["flow"] == "from the clone"
    assert not _pulled(rig) and _logged(rig, "pip") == []


@pytest.mark.parametrize("finished", [False, True], ids=["never-ran", "just-finished"])
def test_with_no_run_going_the_background_start_pulls_as_always(tmp_path, finished):
    rig = _second_start_rig(tmp_path)
    if finished:
        _run_lock(rig.home / ".local" / "share" / "embeddington")
    proc = _whole(rig, "--background")
    assert proc.returncode == 0, proc.stderr
    assert _document(proc) == {"already_running": False}
    assert _logged(rig, "pythonpath") == ["[]"]  # the question's alone
    assert _pulled(rig)
    assert not any(" pull " in line for line in _logged(rig, "git"))
    assert _logged(rig, "venv") and _logged(rig, "pip")
    assert "already running" not in proc.stderr


def test_answers_without_background_leave_the_running_install_alone_too(tmp_path):
    rig = _second_start_rig(tmp_path)
    state = rig.home / ".local" / "share" / "embeddington"
    with _a_run_going(state):
        proc = _whole(rig)
    _answered_at_once(rig, proc, state)


def _plain_install(rig, *args):
    """The plain install, with no answers and no terminal."""
    return subprocess.run(
        [_BASH, str(_INSTALL_SH), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=rig.env,
        cwd=rig.root,
        start_new_session=True,
        timeout=120,
    )


def _plain_install_in_a_terminal(rig, typed):
    """The plain install in a terminal of its own, with ``typed`` waiting; code and output."""
    pid, terminal = pty.fork()
    if pid == 0:
        os.chdir(rig.root)
        os.execve(_BASH, [_BASH, str(_INSTALL_SH)], rig.env)
    said = b""
    os.write(terminal, typed.encode())
    try:
        while chunk := os.read(terminal, 4096):
            said += chunk
    except OSError:  # Linux: the other end is closed
        pass
    finally:
        os.close(terminal)
        _pid, ended = os.waitpid(pid, 0)
    return os.waitstatus_to_exitcode(ended), said.decode().replace("\r\n", "\n")


@pytest.mark.parametrize("how", ["--yes", "terminal"])
@pytest.mark.parametrize("can_stop", [True, False])
def test_the_plain_install_leaves_a_running_install_alone(tmp_path, how, can_stop):
    rig = _second_start_rig(tmp_path)
    if not can_stop:  # from before `embeddington stop --background`
        (rig.clone / "installer").unlink()  # the link to this very checkout
        shutil.copytree(_ROOT / "installer", rig.clone / "installer")
        background = rig.clone / "installer" / "background.py"
        background.write_text(background.read_text().replace("def stop(", "def _stop("))
    before = sorted(rig.clone.rglob("*"))
    with _a_run_going(rig.home / ".local" / "share" / "embeddington"):
        if how == "terminal":
            code, said = _plain_install_in_a_terminal(rig, "\n")
        else:
            proc = _plain_install(rig, how)
            code, said = proc.returncode, proc.stdout
    assert code == 0, said
    assert f"An install or update is already running, so I'm leaving {rig.clone} as it is." in said
    own = f"{rig.clone}/.venv/bin/embeddington"
    assert f"To see how it is going: {own} status\n" in said
    assert (f"To stop it: {own} stop --background\n" in said) == can_stop
    assert '"already_running"' not in said and "Traceback" not in said
    assert not _pulled(rig) and _logged(rig, "venv") == [] and _logged(rig, "pip") == []
    assert _logged(rig, "embeddington") == _logged(rig, "embeddington-setup") == []
    assert sorted(p for p in rig.clone.rglob("*") if "__pycache__" not in p.parts) == [
        p for p in before if "__pycache__" not in p.parts
    ]


def test_the_plain_install_goes_on_when_no_run_is_going(tmp_path):
    rig = _second_start_rig(tmp_path)
    proc = _plain_install(rig, "--yes")
    assert _pulled(rig) and _logged(rig, "pip"), proc.stderr
    assert "already running" not in proc.stdout


@pytest.mark.parametrize(
    "broken",
    [
        {"venv": False},
        {"ask_says": "exit 1"},
        {"ask_says": "echo not-json"},
        {"ask_says": "echo '[1]'"},
        {"ask_says": "printf '{}\\n{}\\n'"},
        {"ask_says": "exit 0"},
        {"ask_says": "echo '{}'; exit 1"},
        {"code": False},
    ],
    ids=["no-venv", "broken-python", "junk", "a-list", "two", "empty", "failed", "old-code"],
)
def test_a_question_nobody_can_answer_means_the_normal_way(tmp_path, broken):
    rig = _second_start_rig(tmp_path, **broken)
    with _a_run_going(rig.home / ".local" / "share" / "embeddington"):
        proc = _whole(rig, "--background")
    assert _pulled(rig), proc.stderr
    assert _logged(rig, "venv") and _logged(rig, "pip")
    if broken == {"code": False}:
        _assert_error_document(_document(proc), "install-result", "EMB-14")
    else:
        assert proc.returncode == 0, proc.stderr
        assert _document(proc)["already_running"] is True
    assert "Traceback" not in proc.stderr


def test_yes_hands_the_wizard_yes(tmp_path):
    rig = _rig(tmp_path)
    clone = tmp_path / "clone"
    _script(
        clone / ".venv/bin/embeddington-setup",
        'printf "%s\\n" "$*" >> "$STUB_LOG/embeddington-setup"\n',
    )
    proc = _launch(rig, f'set -- --yes\n{_preamble()}\ncd "{clone}"\nhand_off')
    assert proc.returncode == 0, proc.stderr
    assert _logged(rig, "embeddington-setup") == ["--yes"]


@pytest.mark.parametrize("flags, passed", [("--plain", ["--plain"]), ("", [""])])
def test_install_sh_hand_off_passes_plain(tmp_path, flags, passed):
    """--plain reaches `embeddington` on the interactive branch; without it nothing extra does.

    The scaffold has no controlling terminal, so the branch's `< /dev/tty` is pointed at a
    file; the rest of the shipped function runs as it is.
    """
    rig = _rig(tmp_path)
    clone = tmp_path / "clone"
    _script(
        clone / ".venv/bin/embeddington",
        'printf "%s\\n" "$*" >> "$STUB_LOG/embeddington"\n',
    )
    tty = tmp_path / "fake-tty"
    tty.write_text("")
    body = _extract("hand_off")
    assert "exec .venv/bin/embeddington ${PLAIN:+--plain} < /dev/tty" in body
    # The scaffold's stdout is a pipe, not a terminal: stand in a terminal for `[ -t 1 ]`.
    shipped = body.replace("/dev/tty", str(tty)).replace("[ -t 1 ]", "true")
    script = f'parse_flags {flags}\ncd "{clone}"\nINTERACTIVE=1\n{shipped}\nhand_off'
    proc = _launch(rig, script)
    assert proc.returncode == 0, proc.stderr
    assert _logged(rig, "embeddington") == passed


@pytest.mark.parametrize("flags", ["", "--plain"])
def test_install_sh_hand_off_runs_the_plain_wizard_when_stdout_is_not_a_terminal(tmp_path, flags):
    """`curl ... | bash | tee log` or `bash install.sh > log`: stdin is a tty but stdout is not.

    Bare `embeddington` would only print the status report there and install nothing, so the
    interactive branch hands off to `embeddington-setup`, as it did before the app.
    """
    rig = _rig(tmp_path)
    clone = tmp_path / "clone"
    for name in ("embeddington", "embeddington-setup"):
        _script(clone / ".venv/bin" / name, f'printf "%s\\n" "$*" >> "$STUB_LOG/{name}"\n')
    tty = tmp_path / "fake-tty"
    tty.write_text("")
    shipped = _extract("hand_off").replace("/dev/tty", str(tty))  # `[ -t 1 ]` stays real
    out = tmp_path / "install.log"
    script = f'parse_flags {flags}\ncd "{clone}"\nINTERACTIVE=1\n{shipped}\nhand_off > "{out}"'
    proc = _launch(rig, script)
    assert proc.returncode == 0, proc.stderr
    assert _logged(rig, "embeddington-setup") == [""]
    assert _logged(rig, "embeddington") == []


def test_install_sh_plain_is_listed_in_the_help():
    assert "--plain" in _bash(["usage"], "usage", prelude='ONE_LINER="x"')


def test_the_unattended_branches_do_not_take_plain():
    """--yes and --answers stay as they were: neither passes --plain on."""
    body = _extract("hand_off")
    answers = 'install --answers "$ANSWERS" ${BACKGROUND:+--background} --json 1>&3 3>&-'
    assert f"exec .venv/bin/embeddington {answers}" in body
    assert "exec .venv/bin/embeddington-setup ${YES:+--yes}" in body


def _shellcheck():
    """shellcheck on PATH, or beside this interpreter (shellcheck-py in a venv)."""
    found = shutil.which("shellcheck")
    if found:
        return found
    beside = Path(sys.executable).parent / "shellcheck"
    return str(beside) if beside.exists() else None


def test_shellcheck_clean():
    """CI runs shellcheck on install.sh too; this is the same check, run locally."""
    shellcheck = _shellcheck()
    if not shellcheck:
        pytest.skip("shellcheck isn't installed here; CI runs it")
    proc = subprocess.run([shellcheck, str(_INSTALL_SH)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stdout + proc.stderr


def test_bash_can_parse_the_whole_script():
    """`bash -n` reads every line and runs none of them."""
    proc = subprocess.run([_BASH, "-n", str(_INSTALL_SH)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# --- the launcher's own failures, in the JSON modes ----------------------------
#
# With --plan --json or --answers the caller is promised one document on stdout. When the
# launcher itself stops (no git, no Python, no network, an unusable answers file) that
# document is an error: the card the person sees on stderr, with the engine's card fields.


def _document(proc):
    """The one JSON document on stdout. json.loads refuses anything printed beside it."""
    assert proc.stdout.endswith("\n"), proc.stdout
    return json.loads(proc.stdout)


def _assert_error_document(doc, kind, code):
    assert list(doc) == ["schema", "kind", "error"]
    assert doc["schema"] == 1
    assert doc["kind"] == kind
    error = doc["error"]
    assert list(error) == list(cards.card(SetupError(code, "summary", "fix")))
    assert error["code"] == code
    assert error["anchor"] == cards.anchor(code)
    assert error["fix_command"] is None
    assert error["evidence"] is None
    assert error["summary"] and error["fix"]


def _fake_python(rig):
    """A python3.12 on PATH that is this interpreter: real enough to read a JSON file."""
    _script(rig.bin / "python3.12", f'exec "{sys.executable}" "$@"\n')


def _no_git(rig):
    _fake_python(rig)


def _no_python(rig):
    _script(rig.bin / "git", _GIT)
    _script(rig.bin / "curl", "exit 6\n")  # couldn't resolve astral.sh


def _no_repo(rig):
    _fake_python(rig)
    _script(rig.bin / "git", "exit 128\n")


def _no_clone(rig):
    _fake_python(rig)
    _script(rig.bin / "git", '[ "$1" = ls-remote ] || exit 128\n')


def _no_pip(rig):
    _world(rig)
    _script(
        rig.stubs / "venv-python",
        'case "$*" in *"-m pip install"*) echo "pip chatter on stdout" ;; esac\nexit 1\n',
    )


@pytest.mark.parametrize(
    "setup, code",
    [
        (_no_git, "EMB-11"),
        (_no_python, "EMB-12"),
        (_no_repo, "EMB-13"),
        (_no_clone, "EMB-13"),
        (_no_pip, "EMB-14"),
    ],
)
def test_a_failed_plan_still_prints_one_document(tmp_path, setup, code):
    rig = _rig(tmp_path)
    setup(rig)
    proc = _plan(rig)
    assert proc.returncode == 1, proc.stderr
    _assert_error_document(_document(proc), "install-plan", code)
    assert f"[{code}]" in proc.stderr  # the person reading stderr still gets the card


# A CI mirror's clone URL can carry credentials, as user:token@ or as token@.
_CLONE_URLS = [
    pytest.param("https://ci:CANARYTOKEN@127.0.0.1:9/x.git", "CANARYTOKEN", id="user-and-token"),
    pytest.param("https://CANARYTOK@127.0.0.1:9/x.git", "CANARYTOK", id="token-only"),
]


@pytest.mark.parametrize("url, canary", _CLONE_URLS)
@pytest.mark.parametrize("setup", [_no_repo, _no_clone], ids=["reachability", "plan-download"])
def test_the_clone_urls_credentials_stay_out_of_the_plan_document(tmp_path, setup, url, canary):
    """R57: both EMB-13 summaries name the clone URL, and they reach stderr and the one
    document on stdout. The userinfo is shown as ***; the host stays readable."""
    rig = _rig(tmp_path)
    setup(rig)
    proc = _plan(rig, env={"EMBEDDINGTON_CLONE_URL": url})
    assert proc.returncode == 1, proc.stderr
    doc = _document(proc)
    _assert_error_document(doc, "install-plan", "EMB-13")
    assert canary not in proc.stdout and canary not in proc.stderr
    assert "https://***@127.0.0.1:9/x.git" in doc["error"]["summary"]


@pytest.mark.parametrize("url, canary", _CLONE_URLS)
def test_the_clone_urls_credentials_stay_out_of_the_answers_document(tmp_path, url, canary):
    rig = _rig(tmp_path)
    _no_repo(rig)
    proc = _launch(
        rig,
        f"set -- --answers answers.json\n{_preamble()}\ncheck_prerequisites",
        env={"EMBEDDINGTON_CLONE_URL": url},
    )
    assert proc.returncode == 1, proc.stderr
    doc = _document(proc)
    _assert_error_document(doc, "install-result", "EMB-13")
    assert canary not in proc.stdout and canary not in proc.stderr


@pytest.mark.parametrize(
    "setup, answers, code",
    [
        (_no_git, '{"runtime": "use"}', "EMB-11"),
        (_no_repo, '{"runtime": "use"}', "EMB-13"),
        (_fake_python, "not json", "EMB-73"),
        (_fake_python, '{"install_dir": ""}', "EMB-73"),
    ],
)
def test_failed_answers_still_print_one_document(tmp_path, setup, answers, code):
    rig = _rig(tmp_path)
    setup(rig)
    if code == "EMB-73":
        _script(rig.bin / "git", _GIT)
    (tmp_path / "answers.json").write_text(answers)
    proc = _launch(
        rig, f"set -- --answers answers.json\n{_preamble()}\ncheck_prerequisites\nanswers_dir"
    )
    assert proc.returncode == 1, proc.stderr
    _assert_error_document(_document(proc), "install-result", code)
    assert f"[{code}]" in proc.stderr


def _launcher_codes():
    return sorted(set(re.findall(r"\bfail (EMB-\d\d)\b", _INSTALL_SH.read_text())))


@pytest.mark.parametrize(
    "args, kind", [("--plan --json", "install-plan"), ("--answers a.json", "install-result")]
)
def test_every_launcher_card_is_the_engines_card(tmp_path, args, kind):
    """Twin pin: for every code install.sh can raise, the document's fields are
    cards.card()'s and its anchor is cards.anchor()'s, and the card on stderr links the
    same place."""
    codes = _launcher_codes()
    assert {"EMB-11", "EMB-12", "EMB-13", "EMB-14", "EMB-16", "EMB-73", "EMB-99"} <= set(codes)
    rig = _rig(tmp_path)
    for code in codes:
        assert code in CODES, code
        proc = _launch(
            rig, f'set -- {args}\n{_preamble()}\nfail {code} "Summary {code}." "Fix {code}."'
        )
        assert proc.returncode == 1, (code, proc.stderr)
        doc = _document(proc)
        _assert_error_document(doc, kind, code)
        assert doc["error"]["summary"] == f"Summary {code}."
        assert doc["error"]["fix"] == f"Fix {code}."
        assert f"[{code}]  {cards.anchor(code)}" in proc.stderr


@pytest.mark.parametrize("locale", [None, "C.UTF-8"])
def test_error_documents_escape_what_json_needs(tmp_path, locale):
    rig = _rig(tmp_path)
    nasty = 'a "quoted" C:\\dir\\, a\ttab, a\nnewline, cr\r, \x01 and \x1f, & and — ✓'
    proc = _launch(
        rig,
        f"set -- --plan --json\n{_preamble()}\nfail EMB-13 {shlex.quote(nasty)} 'Fix it.'",
        env={"LC_ALL": locale} if locale else None,
    )
    assert proc.returncode == 1, proc.stderr
    assert _document(proc)["error"]["summary"] == nasty


def test_an_unexpected_stop_still_prints_one_document(tmp_path):
    """set -e can stop the run where no card is raised (a clone that can't be written, a
    cd that fails). In a JSON mode that still leaves one document, EMB-99's, and exit 1.
    The stand-in is a failing command, not `( exit N )`: bash 3.2's set -e lets a failing
    subshell pass."""
    rig = _rig(tmp_path)
    proc = _launch(
        rig, f"set -- --answers a.json\n{_preamble()}\nsh -c 'exit 128'\necho NOT_REACHED"
    )
    assert proc.returncode == 1, proc.stderr
    _assert_error_document(_document(proc), "install-result", "EMB-99")
    assert "[EMB-99]" in proc.stderr
    assert "NOT_REACHED" not in proc.stdout + proc.stderr


def _bootstrap_trap():
    """The trap install.sh sets right after making the bootstrap log, verbatim."""
    found = re.search(r"^BOOTSTRAP_LOG=.*\n(trap .*)$", _INSTALL_SH.read_text(), re.M)
    assert found, "install.sh no longer sets an EXIT trap right after making the log"
    return found.group(1)


def test_one_exit_handler_tidies_up_and_keeps_the_promise(tmp_path):
    """The bootstrap log's cleanup shares the EXIT handler: a second `trap '...' EXIT`
    would silently replace the JSON fallback for the rest of the run."""
    traps = re.findall(r"^\s*trap (.+?) EXIT\b", _INSTALL_SH.read_text(), re.M)
    assert len(traps) >= 3, traps  # json_streams, the bootstrap log, and the hand-off
    assert set(traps) <= {"on_exit", "-"}, traps
    rig = _rig(tmp_path)
    log = tmp_path / "boot.log"
    log.write_text("pip said things")
    stopped = f'BOOTSTRAP_LOG="{log}"\n{_bootstrap_trap()}\nsh -c "exit 5"'
    proc = _launch(rig, f"set -- --answers a.json\n{_preamble()}\n{stopped}")
    assert proc.returncode == 1, proc.stderr
    _assert_error_document(_document(proc), "install-result", "EMB-99")
    assert not log.exists()


def test_human_mode_failures_stay_text(tmp_path):
    """No --plan or --answers: the card goes to stderr as always, no document is printed,
    and a set -e stop keeps its own exit status while the bootstrap log is still removed."""
    rig = _rig(tmp_path)
    carded = _launch(rig, f'set -- --yes\n{_preamble()}\nfail EMB-11 "No git." "Install git."')
    assert carded.returncode == 1
    assert "[EMB-11]" in carded.stderr
    assert '"schema"' not in carded.stdout + carded.stderr
    log = tmp_path / "boot.log"
    log.write_text("pip said things")
    stopped = _launch(
        rig,
        f'set -- --yes\n{_preamble()}\nBOOTSTRAP_LOG="{log}"\n{_bootstrap_trap()}\nsh -c "exit 7"',
    )
    assert stopped.returncode == 7, stopped.stderr
    assert '"schema"' not in stopped.stdout + stopped.stderr
    assert "EMB-99" not in stopped.stderr
    assert not log.exists()


def test_the_exit_handler_trusts_only_this_run(tmp_path):
    """JSON_KIND, JSON_SENT and BOOTSTRAP_LOG are the launcher's own: values inherited
    from the caller's environment must not suppress the document, misroute a card, or
    get a file deleted that this run never made."""
    rig = _rig(tmp_path)
    keep = tmp_path / "not-ours.txt"
    keep.write_text("someone else's file")
    inherited = {"JSON_SENT": "1", "BOOTSTRAP_LOG": str(keep)}
    proc = _launch(rig, f'set -- --answers a.json\n{_preamble()}\nsh -c "exit 3"', env=inherited)
    assert proc.returncode == 1, proc.stderr
    _assert_error_document(_document(proc), "install-result", "EMB-99")
    assert keep.exists()
    human = _launch(
        rig,
        f'set -- --yes\n{_preamble()}\nfail EMB-11 "No git." "Install git."',
        env={"JSON_KIND": "install-plan"},
    )
    assert human.returncode == 1
    assert '"schema"' not in human.stdout + human.stderr
    assert "Bad file descriptor" not in human.stderr


# --- an install folder that was moved ------------------------------------------


def _an_install(folder):
    """A folder that looks like an install: a clone with its settings file."""
    (folder / ".git").mkdir(parents=True)
    (folder / "consumer").mkdir()
    (folder / "consumer" / "docker-compose.yml").write_text("")
    (folder / "consumer" / ".env").write_text("")
    return folder


def _recorded_at(rig, folder):
    """Record ``folder`` as the install's place, the way the wizard does."""
    state = rig.home / ".local" / "share" / "embeddington"
    state.mkdir(parents=True, exist_ok=True)
    (state / "install_path").write_text(f"{folder}\n")


def _asked(rig, typed):
    """Run the question with ``typed`` as the person's keyboard; the DIR it settled on."""
    keyboard = rig.root / "keyboard"
    keyboard.write_text(typed)
    question = _extract("ask_where_it_went").replace("/dev/tty", "/dev/fd/8")
    # One open file, read line by line: reopening it each time would start it over.
    script = (
        f'{question}\nexec 8<>"{keyboard}"\ndefault_install_dir\nDIR=\n'
        'if ask_where_it_went; then echo "found=$DIR"; else echo "not found"; fi'
    )
    script = script.replace("> /dev/fd/8", ">&2").replace("< /dev/fd/8", "<&8")
    return _launch(rig, script)


def test_a_recorded_folder_that_is_gone_is_named(tmp_path):
    rig = _rig(tmp_path)
    _recorded_at(rig, tmp_path / "old place")
    proc = _launch(rig, 'default_install_dir\nprintf "%s|%s" "$GONE_DIR" "$DEFAULT_DIR"')
    assert proc.stdout == f"{tmp_path}/old place|{rig.home}/embeddington", proc.stderr


def test_a_folder_only_the_nightly_job_knew_is_named_too(tmp_path):
    rig = _rig(tmp_path)
    line = f"0 6 * * * cd {tmp_path}/old && .venv/bin/embeddington-setup --yes"
    _script(rig.bin / "crontab", f"echo '{line}'\n")
    proc = _launch(rig, 'default_install_dir\nprintf "%s" "$GONE_DIR"')
    assert proc.stdout == f"{tmp_path}/old", proc.stderr


def test_nothing_is_gone_on_a_new_computer_or_with_the_install_in_place(tmp_path):
    rig = _rig(tmp_path)
    show = 'default_install_dir\nprintf "[%s]" "$GONE_DIR"'
    assert _launch(rig, show).stdout == "[]"
    _recorded_at(rig, _an_install(tmp_path / "here"))
    assert _launch(rig, show).stdout == "[]"


def test_a_named_install_folder_still_knows_what_is_gone(tmp_path):
    """EMBEDDINGTON_INSTALL_DIR skips the question, not the re-pointing after a move."""
    rig = _rig(tmp_path)
    _recorded_at(rig, tmp_path / "old")
    proc = _launch(
        rig,
        'default_install_dir\nprintf "%s|%s" "$GONE_DIR" "$DEFAULT_DIR"',
        env={"EMBEDDINGTON_INSTALL_DIR": "/srv/new"},
    )
    assert proc.stdout == f"{tmp_path}/old|/srv/new", proc.stderr


def test_the_question_takes_the_new_folder(tmp_path):
    rig = _rig(tmp_path)
    _recorded_at(rig, tmp_path / "old")
    _an_install(rig.home / "my tools" / "embeddington")
    proc = _asked(rig, "~/my tools/embeddington\n")
    assert proc.stdout == f"found={rig.home}/my tools/embeddington\n", proc.stderr
    assert f"{tmp_path}/old" in proc.stderr  # which folder it means


def test_the_question_takes_the_folder_it_was_moved_into(tmp_path):
    """`mv ~/embeddington ~/tools` puts it in ~/tools/embeddington; people type ~/tools."""
    rig = _rig(tmp_path)
    _recorded_at(rig, rig.home / "embeddington")
    _an_install(rig.home / "tools" / "embeddington")
    assert _asked(rig, "~/tools\n").stdout == f"found={rig.home}/tools/embeddington\n"


def test_the_question_is_asked_again_when_nothing_is_there(tmp_path):
    rig = _rig(tmp_path)
    _recorded_at(rig, tmp_path / "old")
    _an_install(tmp_path / "new")
    other = tmp_path / "other-project"
    (other / ".git").mkdir(parents=True)  # a clone of something else is not an install
    proc = _asked(rig, f"/nowhere\n{other}\n{tmp_path}/new\n")
    assert proc.stdout == f"found={tmp_path}/new\n", proc.stderr
    assert "no embeddington install in /nowhere" in proc.stderr
    assert f"no embeddington install in {other}" in proc.stderr


@pytest.mark.parametrize("typed", ["\n", ""])
def test_enter_means_it_was_deleted(tmp_path, typed):
    rig = _rig(tmp_path)
    _recorded_at(rig, tmp_path / "old")
    proc = _asked(rig, typed)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "not found\n"


def test_an_unattended_run_says_the_folder_is_gone_and_how_to_name_the_new_one(tmp_path):
    rig = _rig(tmp_path)
    _recorded_at(rig, tmp_path / "old")
    script = 'default_install_dir\nDIR="$DEFAULT_DIR"\nnote_gone_install'
    proc = _launch(rig, script)
    assert f"{tmp_path}/old" in proc.stdout
    assert "EMBEDDINGTON_INSTALL_DIR" in proc.stdout
    # Named the right folder already: nothing to say.
    named = _launch(
        rig, script, env={"EMBEDDINGTON_INSTALL_DIR": str(_an_install(tmp_path / "new"))}
    )
    assert named.stdout == "", named.stderr


def test_every_way_in_asks_or_says_that_the_install_is_gone():
    """The top level and plan mode both go through the note; a person gets the question."""
    text = _INSTALL_SH.read_text()
    top = text[text.index("# --- The top level, part two") : text.index("# --- macOS: warn before")]
    assert "ask_where_it_went" in top and "note_gone_install" in top
    assert "note_gone_install" in _extract("plan_mode")


def _finish(rig, clone, *, gone="/old", flags=""):
    return _launch(rig, f'parse_flags {flags}\nGONE_DIR="{gone}"\ncd "{clone}"\nfinish_move')


@pytest.mark.parametrize("flags", ["", "--yes", "--answers a.json"])
def test_after_a_move_the_wizard_points_everything_at_the_new_folder(tmp_path, flags):
    """Unattended too: such a run can go on to an install, which leaves Claude's entry alone."""
    rig = _rig(tmp_path)
    clone = _an_install(tmp_path / "new")
    log = 'printf "%s\\n" "$*" >> "$STUB_LOG/setup"\n'
    _script(clone / ".venv/bin/embeddington-setup", log)
    assert _finish(rig, clone, flags=flags).returncode == 0
    assert _logged(rig, "setup") == ["--moved"]
    # In a piped install stdin is the rest of install.sh, which the wizard must not eat.
    assert "embeddington-setup --moved < /dev/null" in _extract("finish_move")


@pytest.mark.parametrize("case", ["not moved", "a new clone"])
def test_nothing_is_re_pointed_without_a_move(tmp_path, case):
    rig = _rig(tmp_path)
    clone = _an_install(tmp_path / "new")
    if case == "a new clone":
        (clone / "consumer" / ".env").unlink()
    _script(clone / ".venv/bin/embeddington-setup", 'echo ran >> "$STUB_LOG/setup"\n')
    proc = _finish(rig, clone, gone="" if case == "not moved" else "/old")
    assert proc.returncode == 0, proc.stderr
    assert _logged(rig, "setup") == []


@pytest.mark.parametrize("code", [1, 2, 3])
def test_a_failed_re_pointing_never_stops_the_installer(tmp_path, code):
    """3 is for a person: an update can't repair Claude Code on Windows either."""
    rig = _rig(tmp_path)
    clone = _an_install(tmp_path / "new")
    _script(clone / ".venv/bin/embeddington-setup", f"exit {code}\n")
    proc = _finish(rig, clone)
    assert proc.returncode == 0, proc.stderr
    assert ("embeddington update" in proc.stdout) is (code != 3)
    assert ("Claude Code on Windows" in proc.stdout) is (code == 3)


def test_a_moved_clones_python_environment_is_set_up_again(tmp_path):
    """The scripts in .venv/bin start with the old folder's path, pip's included, so the
    bootstrap may only ever call the environment's python. Run for real: a venv is made,
    its folder moved, and the shipped steps run in the new place."""
    text = _INSTALL_SH.read_text()
    steps = re.search(r"&& ! \{ (\"\$PY\" -m venv \.venv.*?); \} > ", text, re.S)
    assert steps, "install.sh's bootstrap steps have moved"
    old, new = tmp_path / "old", tmp_path / "new"
    subprocess.run([sys.executable, "-m", "venv", old / ".venv"], check=True)
    old.rename(new)
    assert subprocess.run([new / ".venv/bin/python", "-m", "pip", "--version"]).returncode == 0
    # pip's own work needs a network; ask it only for its version, by the same route.
    shipped = re.sub(r"install --quiet[^\n]*?(?= \\\n|$)", "--version", steps.group(1))
    assert shipped.count("--version") == 2, shipped
    proc = subprocess.run(
        [_BASH, "-c", f'set -eu\nPY="{sys.executable}"\n{shipped}'],
        cwd=new,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr


def test_nothing_runs_or_recommends_a_pip_script():
    """bin/pip can't run after a move, and the advice has to work then too."""
    shipped = [_INSTALL_SH, _ROOT / "docs" / "troubleshooting.md"]
    shipped += sorted((_ROOT / "installer").rglob("*.py"))
    told = [
        f"{path.relative_to(_ROOT)}: {line.strip()}"
        for path in shipped
        for line in path.read_text().splitlines()
        if "bin/pip" in line and not line.lstrip().startswith("#")
    ]
    assert told == []


# What `python -m venv` and pip leave behind, as far as a move is concerned: the
# environment's python works from anywhere, and every other script has the folder's full
# path written into it when it is made, and isn't rewritten while it exists.
_MOVABLE_PYTHON = r"""case "$*" in
  *"-m venv"*)
    mkdir -p .venv/bin
    cp "$STUB_DIR/movable-python" .venv/bin/python
    chmod +x .venv/bin/python
    [ -e .venv/bin/pip ] || printf '#!/bin/sh\nexec "%s" -m pip "$@"\n' \
      "$PWD/.venv/bin/python" > .venv/bin/pip
    chmod +x .venv/bin/pip
    ;;
  *"-m pip install"*"-e "*)
    for name in embeddington embeddington-setup; do
      printf '#!/bin/sh\ncd "%s" || exit 127\n. "$STUB_DIR/%s"\n' "$PWD" "$name" \
        > ".venv/bin/$name"
      chmod +x ".venv/bin/$name"
    done
    ;;
esac
"""
_CLONING_GIT = r"""printf '%s\n' "$*" >> "$STUB_LOG/git"
if [ "$1" = clone ]; then
  for dest in "$@"; do :; done
  mkdir -p "$dest/.git" "$dest/installer" "$dest/consumer"
  : > "$dest/consumer/docker-compose.yml"
fi
"""
# The app: a finished install leaves its settings file and the record of where it is.
_APP = r"""echo "app in $PWD" >> "$STUB_LOG/wizard"
: > consumer/.env
mkdir -p "$HOME/.local/share/embeddington"
pwd > "$HOME/.local/share/embeddington/install_path"
"""


_BUILD_LOCK = ("lock_build", "stopped_waiting", "take_build_lock", "end_build_lock")


def _run_installer(rig, typed):
    """install.sh from its folder question to the end, with ``typed`` at the keyboard.

    Everything it calls outside itself is a stand-in, and HOME is the rig's.
    """
    keyboard = rig.root / "keyboard"
    keyboard.write_text(typed)
    text = _INSTALL_SH.read_text()
    shipped = text[text.index("\ndefault_install_dir\nDIR=") :]
    journal = ("journal_path", "journal_append", "journal_note", "journal_session")
    more = (*journal, "journal_clone_state", "clone_revision", "redact_secrets")
    functions = "\n".join(
        _extract(name) for name in (*more, "is_protected_macos_path", *_BUILD_LOCK)
    )
    script = f"{functions}\n{_extract('ask_where_it_went')}\n{_extract('hand_off')}\n{shipped}"
    for there, here in (("> /dev/tty", ">&2"), ("< /dev/tty", "<&7"), ("[ -t 1 ]", "true")):
        script = script.replace(there, here)
    constants = _constants("JOURNAL_MARKER", "JOURNAL_MAX_BYTES", "BUILD_WAIT_MINUTES")
    setup = f"{constants}\nparse_flags\nINTERACTIVE=1\nPY=python\nexec 7<'{keyboard}'"
    return _launch(rig, f"{setup}\n{script}")


def test_install_then_move_then_run_the_installer_again(tmp_path):
    """The whole journey: the second run finds the moved install, sets it up again there,
    points everything at it and opens it. It never makes a second one."""
    rig = _rig(tmp_path)
    for tool in ("date", "mktemp"):
        (rig.bin / tool).symlink_to(shutil.which(tool))
    _script(rig.bin / "uname", "echo Linux\n")
    _script(rig.bin / "git", _CLONING_GIT)
    _script(rig.bin / "python", _MOVABLE_PYTHON)
    _script(rig.stubs / "movable-python", _MOVABLE_PYTHON)
    (rig.stubs / "embeddington").write_text(_APP)
    (rig.stubs / "embeddington-setup").write_text('echo "$* in $PWD" >> "$STUB_LOG/wizard"\n')

    first = _run_installer(rig, "\n")
    assert first.returncode == 0, first.stderr
    assert _logged(rig, "wizard") == [f"app in {rig.home}/embeddington"]

    (rig.home / "tools").mkdir()
    (rig.home / "embeddington").rename(rig.home / "tools" / "embeddington")
    moved = f"{rig.home}/tools/embeddington"
    second = _run_installer(rig, "~/tools\n")
    assert second.returncode == 0, second.stderr
    assert _logged(rig, "wizard")[1:] == [f"--moved in {moved}", f"app in {moved}"]
    assert [line.split()[0] for line in _logged(rig, "git")].count("clone") == 1
    assert not (rig.home / "embeddington").exists()

    # And from then on it is an ordinary install: offered as the default, nothing re-pointed.
    third = _run_installer(rig, "\n")
    assert third.returncode == 0, third.stderr
    assert _logged(rig, "wizard")[3:] == [f"app in {moved}"]


# --- two launchers at once ------------------------------------------------------------------


def _pip_waits_for(rig, *, then="exit 0"):
    """The first launcher's pip says it is there, and goes on once ``go`` exists."""
    path = rig.stubs / "venv-python"
    path.write_text(
        path.read_text().replace(
            '*"-m pip"*) ',
            '*"-m pip"*) if mkdir "$STUB_DIR/first" 2>/dev/null; then '
            'while [ ! -e "$STUB_DIR/go" ]; do "$STUB_DIR/pause"; done; '
            f"{then}; fi; ",
        )
    )
    (rig.stubs / "pause").symlink_to(shutil.which("true"))


def _start(rig, name, script=_INSTALL_SH):
    """Start a launcher; what it says is in ``said``, a file, so that no reading can hang."""
    said = rig.root / f"{name}.txt"
    with said.open("w") as out:
        proc = subprocess.Popen(
            [_BASH, str(script), "--yes"], stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, env=rig.env, cwd=rig.root, start_new_session=True,
        )  # fmt: skip
    proc.said = said
    return proc


def _until(reached, *procs):
    end = time.monotonic() + 30
    while not reached():
        assert time.monotonic() < end, [p.said.read_text() for p in procs]
        assert all(p.poll() is None for p in procs), [p.said.read_text() for p in procs]
        time.sleep(0.02)


def _says_it_waits(proc):
    _until(lambda: _WAITS in proc.said.read_text(), proc)


def _ended(proc):
    proc.wait(60)
    return proc.said.read_text()


_WAITS = "Another installer is setting up embeddington. Waiting for it, for up to 15 minutes ..."


@contextlib.contextmanager
def _two(rig, second=_INSTALL_SH):
    """The first launcher in the middle of its pip, and a second one started beside it."""
    first = _start(rig, "first")
    procs = [first]
    try:
        _until((rig.stubs / "first").exists, first)
        procs.append(_start(rig, "second", second))
        yield procs
    finally:
        (rig.stubs / "go").touch()
        for proc in procs:
            proc.kill()
            proc.wait(30)


def test_of_two_launchers_one_builds_and_the_other_waits_for_it(tmp_path):
    rig = _second_start_rig(tmp_path, venv=False)
    _pip_waits_for(rig)
    with _two(rig) as (first, second):
        _says_it_waits(second)
        assert len(_logged(rig, "venv")) == 1
        (rig.stubs / "go").touch()
        assert "Waiting for it" not in _ended(first)
        said = _ended(second)
    assert (first.returncode, second.returncode) == (0, 0), said
    assert len(_logged(rig, "venv")) == 1 and "Setting up the Python environment" not in said
    assert _logged(rig, "embeddington") == ["--yes", "--yes"]  # both went on to the wizard
    assert sum(" merge --ff-only " in line for line in _logged(rig, "git")) == 1


@pytest.mark.parametrize("how", ["fails", "is killed"])
def test_the_one_that_waited_builds_when_the_first_did_not_finish(tmp_path, how):
    rig = _second_start_rig(tmp_path, venv=False)
    _pip_waits_for(rig, then="exit 1")
    with _two(rig) as (first, second):
        _says_it_waits(second)
        if how == "is killed":
            first.kill()  # its pip ends a moment later
        (rig.stubs / "go").touch()
        said = _ended(second)
    assert first.returncode != 0 and second.returncode == 0, said
    assert len(_logged(rig, "venv")) == 2 and _logged(rig, "embeddington") == ["--yes"]


def _helper_of(proc):
    """The Python that waits for the lock on behalf of a launcher this test started, or None."""
    children = Path(f"/proc/{proc.pid}/task/{proc.pid}/children").read_text().split()
    for pid in children:
        with contextlib.suppress(OSError):
            if b"fcntl.flock(8" in Path(f"/proc/{pid}/cmdline").read_bytes():
                return int(pid)
    return None


@pytest.mark.skipif(not Path("/proc/self/task").exists(), reason="needs /proc")
def test_one_whose_wait_is_killed_stops_and_builds_nothing(tmp_path):
    rig = _second_start_rig(tmp_path, venv=False)
    _pip_waits_for(rig)
    with _two(rig) as (first, second):
        _says_it_waits(second)
        found = []  # looked up once: /proc can leave a child out for a moment
        _until(lambda: found.append(_helper_of(second)) or found[-1], second)
        os.kill(found[-1], signal.SIGTERM)
        said = _ended(second)
        assert second.returncode == 1 and "[EMB-94]" in said
        assert first.poll() is None and len(_logged(rig, "venv")) == 1


def test_the_one_that_waits_gives_up_in_the_end(tmp_path):
    rig = _second_start_rig(tmp_path, venv=False)
    _pip_waits_for(rig)
    text = _INSTALL_SH.read_text()
    assert text.count("\nBUILD_WAIT_MINUTES=15\n") == 1
    impatient = tmp_path / "impatient.sh"
    impatient.write_text(text.replace("\nBUILD_WAIT_MINUTES=15\n", "\nBUILD_WAIT_MINUTES=0\n"))
    with _two(rig, impatient) as (first, second):
        said = _ended(second)
        assert second.returncode == 1 and "[EMB-94]" in said
        assert first.poll() is None and len(_logged(rig, "venv")) == 1


_LOOKS = """import fcntl, os, sys
fcntl.flock(open(sys.argv[1]), fcntl.LOCK_EX | fcntl.LOCK_NB)
print("free")
try:
    os.fstat(8)
    print("still-open")
except OSError:
    pass
"""


def test_the_lock_is_let_go_before_the_wizard_starts(tmp_path):
    """The app can stay open for hours."""
    rig = _second_start_rig(tmp_path)
    lock = rig.home / ".local" / "share" / "embeddington" / "setup.lock"
    looks = tmp_path / "looks.py"
    looks.write_text(_LOOKS)
    python, look, held = (shlex.quote(str(p)) for p in (sys.executable, looks, lock))
    _script(rig.stubs / "embeddington", f"exec {python} {look} {held}\n")
    proc = _plain_install(rig, "--yes")
    assert proc.returncode == 0 and "free" in proc.stdout, proc.stderr
    assert "still-open" not in proc.stdout


def test_a_state_folder_that_takes_no_lock_stops_nothing(tmp_path):
    rig = _second_start_rig(tmp_path)
    (rig.home / ".local").write_text("not a folder")
    proc = _plain_install(rig, "--yes")
    assert proc.returncode == 0 and _logged(rig, "embeddington") == ["--yes"], proc.stderr
