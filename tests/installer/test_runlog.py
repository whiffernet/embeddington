"""The run journal: every subprocess the wizard fires, appended where support can read it.

The bar these tests hold: a journal that breaks an install is worse than no journal, so
the unwritable-destination cases matter as much as the happy path.
"""

import io
import os
import time

import pytest
from rich.console import Console

from installer import runlog
from installer.runner import RunResult
from tests.installer.conftest import FakeRun


def open_at(tmp_path, **kwargs):
    return runlog.open_log(tmp_path / "state", **kwargs)


def text(tmp_path):
    return runlog.log_path(tmp_path / "state").read_text()


def consumer(tmp_path):
    """``repo/consumer/.env`` holding the generated password, as an install leaves it."""
    folder = tmp_path / "repo" / "consumer"
    folder.mkdir(parents=True)
    (folder / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARYPASS\n")
    return folder


def passwords(folder):
    """The redactor the callers build: URLs scrubbed and this install's passwords blanked."""
    from installer import stack

    return runlog.redactor(lambda: stack._known_passwords(folder, env={}))


# What a failing git or pip says, with a credential in it: a URL's userinfo or a password.
LEAKY = "fatal: unable to access 'https://ci:CANARYTOKEN@github.com/x.git/': 403\nsaid CANARYPASS"
FAILURES = [
    pytest.param(LEAKY, ("CANARYTOKEN", "CANARYPASS"), id="git-url-and-password"),
    pytest.param(
        "ERROR: No matching distribution (from https://u:CANARYPIP@pypi.corp/simple/)",
        ("CANARYPIP",),
        id="pip-index-url",
    ),
    pytest.param(
        "fatal: repository 'https://CANARYTOK@host.example/x.git/' not found",
        ("CANARYTOK",),
        id="token-only-url",
    ),
]


# --- wrapping the runner --------------------------------------------------------


def test_wrapped_run_returns_the_result_untouched(tmp_path):
    inner = FakeRun([RunResult(3, "out", "err")])
    wrapped = runlog.wrap(inner, open_at(tmp_path))
    assert wrapped(["docker", "info"]) == RunResult(3, "out", "err")


def test_wrapped_run_forwards_every_keyword(tmp_path):
    inner = FakeRun()
    wrapped = runlog.wrap(inner, open_at(tmp_path))
    wrapped(["docker", "compose", "ps"], cwd="/somewhere", stream=True, stdin_devnull=True)
    call = inner.calls[0]
    assert call["cwd"] == "/somewhere" and call["stream"] and call["stdin_devnull"]


def test_records_argv_and_return_code(tmp_path):
    wrapped = runlog.wrap(FakeRun([RunResult(1, "", "")]), open_at(tmp_path))
    wrapped(["docker", "info"])
    assert "docker info" in text(tmp_path)
    assert "rc=1" in text(tmp_path)


def test_records_stderr_only_for_failures(tmp_path):
    log = open_at(tmp_path)
    runlog.wrap(FakeRun([RunResult(0, "", "a warning nobody needs")]), log)(["docker", "info"])
    runlog.wrap(FakeRun([RunResult(1, "", "Cannot connect to the daemon")]), log)(["docker", "ps"])
    body = text(tmp_path)
    assert "a warning nobody needs" not in body
    assert "Cannot connect to the daemon" in body


def test_streamed_calls_are_marked_and_carry_no_body(tmp_path):
    """stream=True inherits the terminal and returns empty out/err by contract, so the
    journal says so rather than recording a misleading blank."""
    wrapped = runlog.wrap(FakeRun([RunResult(1, "", "")]), open_at(tmp_path))
    wrapped(["docker", "compose", "up", "-d", "--build"], stream=True)
    assert "[streamed]" in text(tmp_path)


def test_argv_is_recorded_verbatim(tmp_path):
    """[CRITIC] This is the property that keeps the journal safe to share: no installer
    subprocess carries a secret in argv today, and this fails if one ever starts to."""
    wrapped = runlog.wrap(FakeRun(), open_at(tmp_path))
    wrapped(["crontab", "/tmp/x"])
    assert "crontab /tmp/x" in text(tmp_path)


# --- redaction: run.log is the file people are told to send (R48) ----------------


@pytest.mark.parametrize("url", ["https://ci:CANARYTOK@github.com/x.git", "https://CANARYTOK@h/x"])
def test_url_credentials_never_reach_the_journal_by_default(tmp_path, url):
    """With no redactor given, every URL's userinfo is still scrubbed: from the command
    line and from a failure's output tail alike."""
    said = f"fatal: unable to access '{url}/': 403"
    runlog.wrap(FakeRun([RunResult(128, "", said)]), open_at(tmp_path))(["git", "clone", url])
    body = text(tmp_path)
    assert "CANARYTOK" not in body
    assert "rc=128" in body
    assert "://***@" in body and "unable to access" in body  # the rest stays readable


@pytest.mark.parametrize("said, hidden", FAILURES)
def test_a_failing_commands_output_is_redacted_in_the_journal(tmp_path, said, hidden):
    redact = passwords(consumer(tmp_path))
    runlog.wrap(FakeRun([RunResult(1, "", said)]), open_at(tmp_path), redact=redact)(
        ["git", "pull"]
    )
    body = text(tmp_path)
    assert "git pull  rc=1" in body
    assert not [word for word in hidden if word in body], body


def test_a_known_password_on_the_command_line_is_redacted(tmp_path):
    redact = passwords(consumer(tmp_path))
    wrapped = runlog.wrap(FakeRun(), open_at(tmp_path), redact=redact)
    wrapped(["sh", "-c", "echo CANARYPASS"])
    body = text(tmp_path)
    assert "CANARYPASS" not in body
    assert f"sh -c echo {runlog.REDACTED}  rc=0" in body


def test_a_password_made_after_the_wrap_is_still_redacted(tmp_path):
    """A fresh install generates consumer/.env partway through the run."""
    folder = tmp_path / "repo" / "consumer"
    folder.mkdir(parents=True)
    run = FakeRun([RunResult(0, "", ""), RunResult(1, "", "said CANARYPASS")])
    wrapped = runlog.wrap(run, open_at(tmp_path), redact=passwords(folder))
    wrapped(["docker", "info"])
    (folder / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARYPASS\n")
    wrapped(["docker", "compose", "ps"])
    assert "CANARYPASS" not in text(tmp_path)


def test_a_redactor_hides_a_secret_made_during_the_run_and_forgets_none():
    """An older install has its password when the run starts, and gets Qdrant's key halfway."""
    held = [["CANARYPASS"], ["CANARYPASS", "CANARYKEY"], [], OSError("unreadable")]

    def find():
        now = held.pop(0)
        if isinstance(now, OSError):
            raise now
        return now

    redact = runlog.redactor(find)
    hidden = f"{runlog.REDACTED} {runlog.REDACTED}"
    assert redact("CANARYPASS") == runlog.REDACTED
    for _ in range(3):  # there, then gone from the file, then a file that can't be read
        assert redact("CANARYPASS CANARYKEY") == hidden


def test_the_log_of_the_run_that_makes_qdrants_key_hides_it(tmp_path):
    from installer import stack

    folder = consumer(tmp_path)
    redact = passwords(folder)
    assert redact("CANARYPASS") == runlog.REDACTED
    assert stack.ensure_qdrant_key(folder / ".env") is True
    key = stack.env_file.read_key(folder / ".env", stack.qdrant_key.KEY)
    assert key not in redact(f"started with {key}")


def test_a_redactor_that_cannot_find_its_passwords_still_scrubs_urls():
    def broken():
        raise OSError("unreadable")

    assert runlog.redactor(broken)("https://u:CANARYPW@h/x") == "https://***@h/x"


@pytest.mark.parametrize(
    "plain",
    [
        "git+https://github.com/org/repo@v1.0",  # an @ in the path is a ref, not a user
        "see https://pypi.org/simple/ and git@github.com:org/repo.git",
        "no url at all: user@example.com",
    ],
)
def test_url_scrubbing_leaves_urls_without_credentials_alone(plain):
    assert runlog.redact_urls(plain) == plain


@pytest.mark.parametrize(
    "text, shown",
    [
        ("https://ci:CANARY@github.com/x.git", "https://***@github.com/x.git"),
        ("https://CANARY@host/x", "https://***@host/x"),
        ("http://me@x.com:CANARY@h:8529/db", "http://***@h:8529/db"),
        ("url=http://u:CAN/ARY@h/x", "url=http://***@h/x"),
        ("'https://a:CANARY@h/' and https://b:CANARY@h2/", "'https://***@h/' and https://***@h2/"),
    ],
)
def test_url_scrubbing_hides_the_whole_userinfo(text, shown):
    assert runlog.redact_urls(text) == shown


@pytest.mark.parametrize(
    "text, hidden",
    [
        ("https://ci:CANARY@github.com/x.git", ["ci:CANARY"]),
        ("http://me@x.com:CANARY@h:8529/db", ["me@x.com:CANARY"]),
        ("'https://a:CANARY@h/' and https://b:CANARY@h2/", ["a:CANARY", "b:CANARY"]),
        ("see https://h.example/x,https://u:CANARY@h/s", ["u:CANARY"]),
        ("https://@h/x", [""]),
        ("git+https://github.com/org/repo@v1.0", []),
    ],
)
def test_userinfo_spans_run_from_the_scheme_to_the_final_at(text, hidden):
    """Each span starts just after a ``://`` and ends just before the userinfo's last ``@``.
    An empty userinfo is a span too: run.log still writes ``***`` for it."""
    spans = list(runlog.userinfo_spans(text))
    assert [text[start:end] for start, end in spans] == hidden
    assert all(text[start - 3 : start] == "://" and text[end] == "@" for start, end in spans)


def _hide(text, spans):
    """``text`` with each span replaced by ``***``, as run.log writes a hidden userinfo."""
    parts, done = [], 0
    for start, end in spans:
        parts += [text[done:start], "***"]
        done = end
    return "".join(parts) + text[done:]


def test_userinfo_spans_name_exactly_what_redact_urls_hides():
    """One reading, shared: the debug bundle masks the spans `userinfo_spans` yields, so they
    must be exactly what run.log hides, on every shared table row and generated line."""
    from tests import test_install_sh as shared

    lines = [row[0] for row in shared._URL_CREDENTIALS + shared._HIDDEN_ON_PURPOSE]
    lines += [row[0] for row in shared._KNOWN_LIMITS + shared._LAUNCHER_COUNTS_BYTES]
    lines += shared._NO_CREDENTIALS + shared._generated_lines()
    for line in lines:
        assert _hide(line, runlog.userinfo_spans(line)) == runlog.redact_urls(line), line


def test_url_scrubbing_stays_linear_on_glued_schemes():
    """Each run of scheme characters is tried once, and a password holding a / never runs
    past the next :// (one holding :// stops 256 characters on), so 200k characters of
    glued schemes take a few milliseconds. A password reading that ran on to the line's
    end would make this quadratic: seconds here. The bound is about a hundred times the
    linear time, measured in this process's CPU time so a busy CI box can't fail it. The
    URL after the last letterless scheme is scrubbed too (#184)."""
    glued = "12://x," * 2_000 + "-://x," * 2_000 + "1.2://h:9/x," * 1_500
    glued += "a://u:x/" * 20_000
    line = f"{glued} 12://x,https://u:CANARYPW@h.example/"
    assert len(line) > 200_000
    start = time.process_time()
    scrubbed = runlog.redact_urls(line)
    assert time.process_time() - start < 1.0
    assert scrubbed.endswith(" 12://x,https://***@h.example/")


def test_the_journal_is_private(tmp_path):
    """Pending entries are 0600, and so is the journal: created so, and tightened if an
    older run left it readable by others."""
    open_at(tmp_path)
    path = runlog.log_path(tmp_path / "state")
    assert path.stat().st_mode & 0o777 == 0o600
    path.chmod(0o644)
    open_at(tmp_path)
    assert path.stat().st_mode & 0o777 == 0o600


def test_a_platform_without_fchmod_still_gets_a_journal(tmp_path, monkeypatch):
    """Native Windows has no os.fchmod. The journal opens there without tightening, rather
    than raising AttributeError out of open_log (#184)."""
    monkeypatch.delattr(os, "fchmod", raising=False)
    log = open_at(tmp_path)
    assert log.enabled
    runlog.note(log, "EMB-21")
    assert "EMB-21" in text(tmp_path)


def test_close_releases_the_file_and_later_writes_are_silent(tmp_path):
    log = open_at(tmp_path)
    handle = log.handle
    log.close()
    assert handle.closed and not log.enabled
    log.write("after close")  # must not raise
    log.close()  # twice is fine
    assert "after close" not in text(tmp_path)


def test_the_wizard_journals_through_the_password_redactor(tmp_path, monkeypatch, capsys):
    """cli.main's own wiring, on fake deps: the wrapped runner it hands the steps redacts
    the URL credentials and the install's password, in the command line and the tail, and
    so does the note it hands them (#184)."""
    from installer import cli, runner
    from tests.installer.test_cli import Recorder, make_deps

    consumer(tmp_path)
    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    monkeypatch.delenv("ARANGO_ROOT_PASSWORD", raising=False)
    monkeypatch.setattr(cli, "_repo_root", lambda: tmp_path / "repo")
    monkeypatch.setattr(runner, "run", lambda cmd, **kw: RunResult(1, "", LEAKY))

    def fake_deps(repo_root, args, run, note=None, **_kw):
        run(["git", "pull", "https://ci:CANARYARGV@github.com/x.git"])
        note("a note: https://ci:CANARYNOTE@github.com/x.git said CANARYPASS")
        return make_deps(Recorder())

    monkeypatch.setattr(cli, "_production_deps", fake_deps)
    cli.main(["--check", "--json"], console=Console(file=io.StringIO()))
    capsys.readouterr()
    body = text(tmp_path)
    assert "git pull https://***@github.com/x.git  rc=1" in body
    assert f"a note: https://***@github.com/x.git said {runlog.REDACTED}" in body
    for word in ("CANARYARGV", "CANARYTOKEN", "CANARYPASS", "CANARYNOTE"):
        assert word not in body, word


def test_note_records_a_free_line(tmp_path):
    log = open_at(tmp_path)
    runlog.note(log, "EMB-21 daemon not reachable")
    assert "EMB-21 daemon not reachable" in text(tmp_path)


def test_note_scrubs_url_credentials_like_wrap(tmp_path):
    """Today every caller hands note text that is already clean; a later one might not
    (#184). With no redactor given, a note's URLs are scrubbed, as wrap's lines are."""
    runlog.note(open_at(tmp_path), "clone https://ci:CANARYNOTE@github.com/x.git failed")
    body = text(tmp_path)
    assert "CANARYNOTE" not in body
    assert "clone https://***@github.com/x.git failed" in body


def test_note_takes_the_redactor_wrap_takes(tmp_path):
    redact = passwords(consumer(tmp_path))
    runlog.note(open_at(tmp_path), "EMB-31 diagnostics\narango said CANARYPASS", redact=redact)
    body = text(tmp_path)
    assert "CANARYPASS" not in body
    assert f"arango said {runlog.REDACTED}" in body


def test_session_header_separates_runs(tmp_path):
    open_at(tmp_path)
    open_at(tmp_path)
    assert text(tmp_path).count(runlog.SESSION_MARKER) == 2


# --- never break the install ----------------------------------------------------


def test_unwritable_destination_still_runs_the_command(tmp_path):
    """A state dir that can't be created (here: the path is a file) must degrade to a
    no-op journal, not an exception on the first subprocess the wizard fires."""
    blocker = tmp_path / "state"
    blocker.write_text("i am a file, not a directory")
    inner = FakeRun([RunResult(0, "", "")])
    wrapped = runlog.wrap(inner, runlog.open_log(blocker))
    assert wrapped(["docker", "info"]).rc == 0
    assert inner.calls[0]["cmd"] == ["docker", "info"]


def test_note_on_a_dead_log_is_silent(tmp_path):
    blocker = tmp_path / "state"
    blocker.write_text("not a directory")
    runlog.note(runlog.open_log(blocker), "EMB-21")  # must not raise


def test_wrap_without_a_log_is_a_passthrough(tmp_path):
    inner = FakeRun([RunResult(7, "", "")])
    assert runlog.wrap(inner, None)(["docker", "info"]).rc == 7


def test_a_write_failure_mid_run_does_not_propagate(tmp_path):
    """The disk can fill between opening the journal and the next command."""
    log = open_at(tmp_path)

    class Exploding:
        def write(self, _):
            raise OSError("No space left on device")

        def flush(self):
            raise OSError("No space left on device")

    log.handle = Exploding()
    assert runlog.wrap(FakeRun(), log)(["docker", "info"]).rc == 0


# --- size cap -------------------------------------------------------------------


def test_oversized_journal_is_trimmed_to_the_cap_on_open(tmp_path):
    """The nightly job appends to this file forever; without a cap it grows unbounded."""
    path = runlog.log_path(tmp_path / "state")
    path.parent.mkdir(parents=True)
    path.write_text("".join(f"line {i}\n" for i in range(50_000)))
    assert path.stat().st_size > 4096

    open_at(tmp_path, cap_bytes=4096)
    assert path.stat().st_size < 4096 * 3


def test_trimming_keeps_the_most_recent_lines(tmp_path):
    path = runlog.log_path(tmp_path / "state")
    path.parent.mkdir(parents=True)
    path.write_text("".join(f"line {i}\n" for i in range(50_000)))

    open_at(tmp_path, cap_bytes=4096)
    body = path.read_text()
    assert "line 49999" in body and "line 0\n" not in body


def test_a_journal_under_the_cap_is_left_alone(tmp_path):
    path = runlog.log_path(tmp_path / "state")
    path.parent.mkdir(parents=True)
    path.write_text("keep me\n")

    open_at(tmp_path, cap_bytes=4096)
    assert "keep me" in path.read_text()


# --- wiring: the wizard's own subprocesses land in the journal --------------------


def test_main_journals_the_commands_its_steps_run(tmp_path, monkeypatch):
    """End-to-end on the seam: cli.main() wraps runner.run once, so a step that shells
    out has its command in the file without the step knowing anything about logging."""
    from installer import cli, runner

    monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(runner, "run", lambda cmd, **kw: RunResult(0, "", ""))

    deps = cli._production_deps(
        tmp_path, object(), runlog.wrap(runner.run, runlog.open_log(tmp_path / "state"))
    )
    deps["git_head"]()

    body = (tmp_path / "state" / runlog.LOG_NAME).read_text()
    assert "git" in body and "rev-parse" in body


def test_compose_failure_diagnostics_reach_the_journal(tmp_path):
    """The wiring, end to end: stack.compose_up hands its stdout-only evidence to note,
    cli._production_deps points note at the journal, and it lands in the file."""
    from installer import cli

    log = runlog.open_log(tmp_path / "state")
    (tmp_path / "consumer").mkdir()
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARY-pw\n")
    run = FakeRun(
        [
            RunResult(0, "", ""),  # no containers yet, so none of another copy
            RunResult(17, "", ""),
            RunResult(0, "arango   Exited (1)\n", ""),
            RunResult(0, "arango | FATAL cannot allocate memory\n", ""),
        ]
    )
    deps = cli._production_deps(tmp_path, object(), run, lambda text: runlog.note(log, text))
    try:
        deps["compose_up"](None)
    except Exception as exc:
        assert getattr(exc, "code", None) == "EMB-31"

    body = (tmp_path / "state" / runlog.LOG_NAME).read_text()
    assert "EMB-31 diagnostics" in body
    assert "cannot allocate memory" in body


def test_stack_module_does_not_import_the_journal():
    """stack.py takes a note callable precisely so it stays free of this layer.

    Checked against the import graph, not the text: the docstring names runlog.note as
    the production wiring, and that reference is the point.
    """
    import ast
    import inspect

    from installer import stack

    tree = ast.parse(inspect.getsource(stack))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
            imported.update(f"{node.module}.{a.name}" for a in node.names)
    assert not any("runlog" in name for name in imported), imported
