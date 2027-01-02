"""Tests for the debug bundle and the logs verb: masking is the point.

Secrets here are CANARY words, never key-shaped literals. Nothing touches the real home,
state dir, docker, clipboard or run journal: a routing fake stands in for ``ctx.run`` and
everything lives under ``tmp_path``.
"""

import argparse
import fcntl
import json
import re
import subprocess
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from installer import background, command, runlog
from installer.engine import bundle, cards, findings, history, jsonout, personal, verbs
from installer.errors import SetupError
from installer.runner import RunResult
from tests import test_install_sh as shared
from tests.installer.test_cli import Recorder, make_deps
from tests.installer.test_status import UP

PERF_SIZE = 1_000_000

SECTIONS = [
    "Versions",
    "Machine",
    "Settings",
    "Status",
    "Pending changes",
    "Recent errors",
    "Claude wiring",
    "Run journal",
    "Background run",
    "Service logs",
]


class Router:
    """A ``ctx.run`` fake that answers by what was asked, and records every call."""

    def __init__(self, compose_log="", compose_error=None, compose_rc=0, compose_err=""):
        self.calls = []
        self.compose_log = compose_log
        self.compose_error = compose_error
        self.compose_rc = compose_rc
        self.compose_err = compose_err

    def __call__(self, cmd, *, timeout=None, stream=False, **_how):
        self.calls.append({"cmd": list(cmd), "timeout": timeout, "stream": stream})
        if cmd[:3] == ["docker", "compose", "logs"]:
            if self.compose_error is not None:
                raise self.compose_error
            if self.compose_rc:
                return RunResult(self.compose_rc, "", self.compose_err)
            return RunResult(0, f"{cmd[-1]}: {self.compose_log}\n", "")
        if cmd[:2] == ["docker", "version"]:
            return RunResult(0, "27.0.1\n", "")
        if cmd[:3] == ["docker", "compose", "version"]:
            return RunResult(0, "2.29.0\n", "")
        if cmd[0] == "git":
            return RunResult(0, "v1.2.3\n", "")
        return RunResult(0, "", "")


@pytest.fixture(autouse=True)
def no_real_machine(monkeypatch):
    """The machine findings probe real ports and disks; every test here stubs them."""
    monkeypatch.setattr(bundle, "collect_findings", lambda ctx: [])


def seed(ctx):
    """Put CANARY secrets in every place the brief names, and return the ctx to use."""
    root = ctx.repo_root
    (root / "consumer").mkdir(parents=True)
    (root / "mcp").mkdir(parents=True)
    (root / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=CANARYONE\nPLAIN=visible\n")
    (root / "mcp" / ".env").write_text("QDRANT_URL=http://u:CANARYTWO@h:6333\n")
    state = ctx.state_dir()
    state.mkdir(parents=True, exist_ok=True)
    (state / "run.log").write_text("starting\npassword=CANARYONE\ndone\n")
    return ctx


def make_ctx(ctx_factory, **kw):
    env = {"SOME_API_KEY": "CANARYTHREE", **kw.pop("env", {})}
    return seed(
        ctx_factory(
            env=env,
            run=kw.pop("run", None)
            or Router("echo CANARYONE CANARYTHREE at http://u:CANARYTWO@h:6333"),
            **kw,
        )
    )


def build(ctx):
    return bundle.build_bundle(ctx, deps=make_deps(Recorder(state=UP)))


# --- mask ---------------------------------------------------------------------------


def test_mask_replaces_known_values_with_their_length():
    assert bundle.mask("a CANARYONE b", ["CANARYONE"]) == "a set (length 9) b"


def test_mask_handles_key_value_colon_and_json_forms_without_a_list():
    text = (
        "ARANGO_ROOT_PASSWORD=CANARYONE\n"
        "api_token: CANARYTWO\n"
        '{"client_secret": "CANARYTHREE", "name": "kept"}\n'
        "export SOME_KEY='CANARYFOUR'\n"
        "NAME=kept\n"
    )
    out = bundle.mask(text, [])
    for word in ("CANARYONE", "CANARYTWO", "CANARYTHREE", "CANARYFOUR"):
        assert word not in out
    assert "ARANGO_ROOT_PASSWORD=set (length 9)" in out
    assert "api_token: set (length 9)" in out
    assert '"client_secret": "set (length 11)"' in out
    assert "NAME=kept" in out and '"name": "kept"' in out


def test_mask_url_password_with_odd_characters_hides_the_user_too():
    out = bundle.mask("see http://me:CANARY%40ONE@host:6333/x and x", [])
    assert "CANARY" not in out
    assert "http://set (length 15)@host:6333/x" in out


def test_mask_longest_value_first_leaves_no_tail():
    out = bundle.mask("v=CANARYONE-EXTRA", ["CANARYONE", "CANARYONE-EXTRA"])
    assert out == "v=set (length 15)"


def test_mask_is_stable_when_run_twice():
    once = bundle.mask("PASSWORD=CANARYONE http://u:CANARYTWO@h", ["CANARYONE"])
    assert bundle.mask(once, ["CANARYONE"]) == once


# --- secret_values ------------------------------------------------------------------


def test_secret_values_reads_env_files_and_the_environment(ctx_factory):
    ctx = make_ctx(ctx_factory)
    found = bundle.secret_values(ctx)
    assert {"CANARYONE", "CANARYTWO", "CANARYTHREE"} <= set(found)
    assert found == sorted(found, key=len, reverse=True)
    assert "visible" not in found


def test_secret_values_skips_short_values_and_unreadable_files(ctx_factory):
    ctx = ctx_factory(env={"A_TOKEN": "abc"})
    assert bundle.secret_values(ctx) == []


@pytest.mark.parametrize(
    "url, taken, users",
    [
        (
            "https://CANARYTOK:x-oauth-basic@github.com",
            {"CANARYTOK:x-oauth-basic", "x-oauth-basic"},
            {"CANARYTOK"},
        ),
        (
            "http://me%40corp:CANARY%2FPW@h:6333",
            {"me%40corp:CANARY%2FPW", "me@corp:CANARY/PW", "CANARY%2FPW", "CANARY/PW"},
            {"me%40corp", "me@corp"},
        ),
    ],
    ids=["token-as-user", "percent-encoded"],
)
def test_secret_values_take_a_url_userinfo_whole_and_its_password_alone(
    ctx_factory, url, taken, users
):
    """A token can sit where the user name goes (``TOKEN:x-oauth-basic@``), so the whole
    userinfo is a known value, as written and percent-decoded, besides the password alone.
    The user name is never one on its own (#187)."""
    found = set(bundle.secret_values(ctx_factory(env={"REMOTE_URL": url})))
    assert taken <= found
    assert not users & found


@pytest.mark.parametrize(
    "url, users",
    [
        ("git+https://ci:CANARYPW@github.com/org/repo.git@v1.0", set()),
        ("git+https://builder:CANARYPW@github.com/org/repo.git@v1.0", {"builder"}),
        ("https://h.example/x,https://u:CANARYPW@pypi.example/s", set()),
    ],
    ids=["later-at", "later-at-long-user", "glued"],
)
def test_secret_values_take_the_password_alone_where_only_run_log_reads_the_url(
    ctx_factory, url, users
):
    """Only run.log's reading finds these URLs' passwords, and it finds the whole userinfo.
    The part after its first ``:`` is taken too, so the password echoed on its own
    elsewhere is masked. The user name is still never one on its own."""
    found = set(bundle.secret_values(ctx_factory(env={"REMOTE_URL": url})))
    assert "CANARYPW" in found
    assert not users & found


# --- the bundle ---------------------------------------------------------------------


def test_bundle_masks_secrets_wherever_they_appear(ctx_factory):
    ctx = make_ctx(ctx_factory)
    text = build(ctx)
    for word in ("CANARYONE", "CANARYTWO", "CANARYTHREE"):
        assert word not in text
    assert "set (length 9)" in text  # CANARYONE / CANARYTWO
    assert "echo set (length 9) set (length 11) at" in text  # CANARYTHREE came from ctx.env
    assert "password=set (length 9)" in text  # the run.log line
    assert "http://set (length 11)@h:6333" in text  # the whole userinfo, user included
    # the compose log line that echoed the password still reads, with the value gone
    assert "echo set (length 9)" in text


def test_bundle_sections_in_order(ctx_factory):
    text = build(make_ctx(ctx_factory))
    heads = [line[3:] for line in text.splitlines() if line.startswith("## ")]
    assert heads == SECTIONS


def _jane(ctx_factory, tmp_path, *, env=None, run=None):
    """A context whose home folder and account name are canaries, with the clone in it."""
    home = tmp_path / "Users" / "canaryjane"
    (home / "embeddington").mkdir(parents=True)
    ctx = ctx_factory(env={"USER": "canaryjane", "HOME": str(home), **(env or {})}, run=run)
    return seed(replace(ctx, home=home, repo_root=home / "embeddington")), home


def test_the_bundle_shows_neither_the_home_folder_nor_the_account_name(ctx_factory, tmp_path):
    """People attach it to a public issue, so it can't carry who they are."""
    log = f"mounted {tmp_path}/Users/canaryjane/embeddington for CanaryJane"
    ctx, home = _jane(ctx_factory, tmp_path, run=Router(log))
    (ctx.state_dir() / "run.log").write_text(
        f"$ {home}/embeddington/.venv/bin/python\ncrontab: no crontab for canaryjane\n"
    )
    err = SetupError("EMB-32", "It broke.", f"Look in {home}/embeddington/consumer")
    cards.record(ctx.state_dir(), err, flow="install")
    out = build(ctx)
    assert "canaryjane" not in out.lower()
    assert "~/embeddington/.venv/bin/python" in out and "no crontab for <user>" in out
    assert "Look in ~/embeddington/consumer" in out
    assert "mounted ~/embeddington for <user>" in out
    for block in re.findall(r"^```json\n(.*?)\n```$", out, re.S | re.M):
        json.loads(block)


def test_a_home_folder_with_an_accent_is_hidden_inside_json_too(ctx_factory, tmp_path):
    home = tmp_path / "Users" / "canaryjosé"
    ctx = replace(make_ctx(ctx_factory, env={"USER": "canaryjosé"}), home=home)
    cards.record(ctx.state_dir(), SetupError("EMB-32", "x", f"See {home}/a"), flow="install")
    out = build(ctx)
    assert "canaryjos" not in out and "See ~/a" in out


def test_the_bundle_hides_another_account_and_a_network_folder(ctx_factory, monkeypatch):
    """The person sees both in full on the screen; a public issue doesn't get them."""
    share = r"\\canaryserver\canaryanna\Claude"
    wsl = r"\\wsl.localhost\Debian\home\canaryanna\emb"
    found = findings.Finding(
        "windows_claude_code", "Claude Code on Windows", "OK", f"installed; {share} isn't here",
        True, {"entry": "Debian, user canaryanna, /home/canaryanna/emb", "path": share, "at": wsl},
    )  # fmt: skip
    monkeypatch.setattr(bundle, "collect_findings", lambda _ctx: [found])
    ctx = make_ctx(ctx_factory)
    out = bundle.build_bundle(ctx)
    assert "canaryanna" not in out and "canaryserver" not in out
    assert "Debian, user <user>, /home/<user>/emb" in out and "wsl.localhost" in out
    who = personal.person(ctx)
    assert bundle._hide_person(out, who) == out


def test_a_secret_that_holds_the_account_name_is_still_hidden_whole(ctx_factory, tmp_path):
    env = {"SOME_API_KEY": "CANARY-canaryjane"}
    ctx, _ = _jane(ctx_factory, tmp_path, env=env, run=Router("got CANARY-canaryjane"))
    out = build(ctx)
    assert "CANARY" not in out and "got set (length 17)" in out


def test_recent_errors_say_which_a_later_run_came_after(ctx_factory):
    """A finished install used to list the errors it had already got past as open."""
    ctx = make_ctx(ctx_factory)
    state = ctx.state_dir()
    for at, code in (("09:00", "EMB-36"), ("11:00", "EMB-34")):
        cards.record(
            state, SetupError(code, "x", "y"), flow="install", at=f"2026-12-05T{at}:00+00:00"
        )

    def ran(hour, ok, flow="install"):
        when = datetime(2026, 12, 5, hour, tzinfo=timezone.utc)
        history.record(
            state,
            flow=flow,
            ok=ok,
            code=None if ok else "EMB-34",
            started=when,
            finished=when,
            actor="you",
            points=None,
            entities=None,
        )

    ran(8, True)  # before both
    ran(10, True)  # after the first
    ran(10, True, "update")  # the first one to come after is the one that is named
    ran(12, False)  # a failed run solves nothing
    section = build(ctx).split("## Recent errors")[1].split("\n## ")[0]
    newest, oldest = json.loads(section.split("```json\n")[1].split("\n```")[0])
    assert (newest["code"], newest["finished_since"]) == ("EMB-34", None)
    assert (oldest["code"], oldest["finished_since"]) == (
        "EMB-36",
        "install at 2026-12-05T10:00:00+00:00",
    )
    assert "finished_since" in section.split("```json")[0]  # it says what the field means


def test_failed_section_does_not_stop_the_bundle(ctx_factory, monkeypatch):
    def boom(_ctx):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(bundle, "collect_findings", boom)
    run = Router(compose_error=subprocess.TimeoutExpired("docker", 30))
    text = build(make_ctx(ctx_factory, run=run))
    assert "(couldn't read: probe exploded)" in text
    assert text.count("(couldn't read:") >= 2  # findings plus each service log
    heads = [line[3:] for line in text.splitlines() if line.startswith("## ")]
    assert heads == SECTIONS


def test_compose_logs_use_a_timeout_and_never_stream(ctx_factory):
    run = Router()
    build(make_ctx(ctx_factory, run=run))
    logs = [c for c in run.calls if c["cmd"][:3] == ["docker", "compose", "logs"]]
    assert [c["cmd"][-1] for c in logs] == ["qdrant", "arango", "embed"]
    assert all(c["timeout"] and not c["stream"] for c in logs)
    assert all(c["cmd"][3:5] == ["--tail", "50"] for c in logs)


def test_bundle_never_reads_claude_configs(ctx_factory):
    ctx = make_ctx(ctx_factory, platform="darwin")
    (ctx.home / ".claude.json").write_text('{"mcpServers": {"other": {"command": "OTHERONE"}}}')
    desktop = ctx.home / "Library" / "Application Support" / "Claude"
    desktop.mkdir(parents=True)
    config = desktop / "claude_desktop_config.json"
    config.write_text('{"x": "OTHERTWO", "mcpServers": {"embeddington-local": {}}}')
    text = build(ctx)
    assert "OTHERONE" not in text and "OTHERTWO" not in text
    # the darwin branch was consulted: status read the file's state, not its content
    assert '"desktop": "wired, never connected"' in text


def test_run_journal_keeps_only_the_last_200_lines(ctx_factory):
    ctx = make_ctx(ctx_factory)
    (ctx.state_dir() / "run.log").write_text("".join(f"line {i}\n" for i in range(500)))
    text = build(ctx)
    assert "line 499" in text and "line 300" in text and "line 299" not in text


# --- the background run -------------------------------------------------------------


@pytest.fixture
def ran(ctx_factory, tmp_path, monkeypatch):
    """A machine whose last background run left ``output`` behind, finished unless said."""
    # `background.read` masks with the clone it runs from: not this one's.
    monkeypatch.setattr(background, "_REPO_ROOT", tmp_path / "clone")

    def make(output, *, flow="install", result='{"schema": 1}'):
        ctx = make_ctx(ctx_factory)
        place = background.folder(ctx.state_dir())
        (place / "run.lock").write_text(json.dumps({"flow": flow}))
        (place / "result.json").write_text(result)
        (place / "output.log").write_bytes(output.encode())
        return ctx

    return make


def background_section(text):
    return text.split("\n## Background run\n")[1].split("\n## Service logs\n")[0]


def test_the_bundle_says_when_there_was_no_background_run(ctx_factory):
    section = background_section(build(make_ctx(ctx_factory)))
    assert section.strip() == "(no background run yet)"


@pytest.mark.parametrize(
    ("flow", "result", "state"),
    [("install", '{"schema": 1}', "finished"), ("update", "", "stopped")],
)
def test_the_bundle_holds_a_background_runs_output(ran, flow, result, state):
    output = "Pulling the images\nTraceback (most recent call last):\nKeyError: 'tag'\n"
    section = background_section(build(ran(output, flow=flow, result=result)))
    assert f"Flow: {flow}. State: {state}." in section
    assert f"```text\n{output}```" in section


def test_the_bundle_says_that_a_background_run_is_going(ran):
    ctx = ran("Pulling the images\n")
    with open(background.folder(ctx.state_dir()) / "run.lock") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        section = background_section(build(ctx))
    assert "Flow: install. State: running." in section and "Pulling the images" in section


def test_a_background_runs_output_holds_no_secret(ran):
    output = (
        "Traceback (most recent call last):\n"
        "RuntimeError: login refused for CANARYONE\n"
        "fetching http://someone:CANARYFOUR@host/file\n"
        "API_KEY=CANARYFIVE\n"
        "sent CANARY\x1b[31mTHREE\x1b[0m\n"
        "sent CANARY\x00ONE\n"
    )
    text = build(ran(output))
    assert "CANARY" not in text
    section = background_section(text)
    assert "RuntimeError: login refused for set (length 9)" in section
    assert "fetching http://set (length " in section and "@host/file" in section
    assert "API_KEY=set (length 10)" in section
    assert "sent set (length 11)\nsent set (length 9)\n" in section


def test_a_line_the_byte_limit_cuts_into_is_left_out(ran):
    """Without its start a secret can't be recognised."""
    kept = "\nafter the long line\n"
    cut_line = "CANARYONE " + "y" * (background.TAIL_BYTES - len("ARYONE ") - len(kept))
    output = "first\n" + cut_line + kept
    assert output.encode()[-background.TAIL_BYTES :].startswith(b"ARYONE ")
    section = background_section(build(ran(output)))
    assert "ARYONE" not in section and "yyy" not in section and "first" not in section
    assert "```text\nafter the long line\n```" in section


def test_only_the_last_200_lines_of_a_background_run_are_kept(ran):
    section = background_section(build(ran("".join(f"out {i};\n" for i in range(500)))))
    assert "out 499;" in section and "out 300;" in section and "out 299;" not in section


def test_a_background_runs_output_names_no_home_folder(ran, tmp_path):
    section = background_section(build(ran(f"cloned into {tmp_path / 'home'}/embeddington\n")))
    assert "cloned into ~/embeddington" in section


def test_an_output_that_cannot_be_read_still_says_how_the_run_went(ran):
    ctx = ran("")
    log = background.folder(ctx.state_dir()) / "output.log"
    log.unlink()
    log.mkdir()
    section = background_section(build(ctx))
    assert "Flow: install. State: finished." in section and "(couldn't read: " in section


# --- the file -----------------------------------------------------------------------


def test_bundle_file_mode_0600(ctx_factory):
    ctx = make_ctx(ctx_factory)
    path = bundle.write_bundle(ctx, "# hi\n")
    assert path.parent == ctx.state_dir() / "bundles"
    assert path.name == "embeddington-debug-20261205T120000Z.md"
    assert path.read_text() == "# hi\n"
    assert path.stat().st_mode & 0o777 == 0o600


def test_unwritable_bundle_is_emb_74(ctx_factory):
    ctx = make_ctx(ctx_factory)
    (ctx.state_dir() / "bundles").write_text("a file where the folder should be")
    with pytest.raises(SetupError) as caught:
        bundle.write_bundle(ctx, "x")
    assert caught.value.code == "EMB-74"


# --- clipboard ----------------------------------------------------------------------


def test_clipboard_falls_back_and_never_raises(ctx_factory, monkeypatch):
    ctx = ctx_factory()
    tools = {"wl-copy": "/bin/wl-copy", "xclip": "/bin/xclip"}
    ctx = replace(ctx, which=tools.get)
    fed = []

    def feed(cmd, text):
        fed.append(cmd[0])
        if cmd[0] == "/bin/wl-copy":
            raise OSError("no display")
        return True

    monkeypatch.setattr(bundle, "_feed_stdin", feed)
    assert bundle.copy_to_clipboard(ctx, "hello") is True
    assert fed == ["/bin/wl-copy", "/bin/xclip"]

    def always_fails(cmd, text):
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(bundle, "_feed_stdin", always_fails)
    assert bundle.copy_to_clipboard(ctx, "hello") is False
    assert bundle.copy_to_clipboard(replace(ctx, which=lambda _n: None), "hello") is False


def test_clipboard_uses_clip_exe_only_on_wsl2(ctx_factory, monkeypatch):
    seen = []
    monkeypatch.setattr(bundle, "_feed_stdin", lambda cmd, text: seen.append(cmd[0]) or True)
    only_clip = {"clip.exe": "/mnt/c/clip.exe"}.get
    base = ctx_factory()
    assert bundle.copy_to_clipboard(replace(base, which=only_clip, platform="linux"), "t") is False
    assert bundle.copy_to_clipboard(replace(base, which=only_clip, platform="wsl2"), "t") is True
    assert seen == ["/mnt/c/clip.exe"]


# --- logs ---------------------------------------------------------------------------


def test_logs_are_masked(ctx_factory):
    ctx = make_ctx(ctx_factory, run=Router("auth failed for CANARYONE and token=CANARYFOUR"))
    out = bundle.logs_text(ctx, service=None, lines=20)
    assert "CANARYONE" not in out and "CANARYFOUR" not in out
    assert "set (length 9)" in out
    for svc in ("qdrant", "arango", "embed"):
        assert svc in out


def test_logs_one_service_asks_for_that_service_and_that_many_lines(ctx_factory):
    run = Router()
    ctx = make_ctx(ctx_factory, run=run)
    bundle.logs_text(ctx, service="arango", lines=7)
    assert [c["cmd"] for c in run.calls] == [["docker", "compose", "logs", "--tail", "7", "arango"]]


def test_logs_failure_is_reported_not_raised(ctx_factory):
    run = Router(compose_error=OSError("no docker"))
    out = bundle.logs_text(make_ctx(ctx_factory, run=run), service="embed", lines=5)
    assert "(couldn't read: no docker)" in out


# --- verbs --------------------------------------------------------------------------


def test_parser_accepts_the_new_verbs_and_limits_logs():
    assert command._parse(["bundle", "--no-copy", "--json"]).no_copy is True
    args = command._parse(["logs", "--service", "embed", "--lines", "30"])
    assert (args.service, args.lines) == ("embed", 30)
    assert command._parse(["logs"]).lines == bundle.DEFAULT_LOG_LINES
    for bad in (
        ["logs", "--service", "postgres"],
        ["logs", "--lines", "0"],
        ["logs", "--lines", "-3"],
        ["logs", "--lines", str(bundle.MAX_LOG_LINES + 1)],
        ["logs", "--lines", "many"],
    ):
        with pytest.raises(SystemExit) as caught:
            command._parse(bad)
        assert caught.value.code == 2


def test_bundle_verb_json_writes_and_copies(ctx_factory, monkeypatch, capsys):
    ctx = make_ctx(ctx_factory)
    monkeypatch.setattr(bundle, "build_bundle", lambda c: "# bundle\n")
    monkeypatch.setattr(bundle, "copy_to_clipboard", lambda c, t: True)
    code = verbs.bundle_verb(argparse.Namespace(no_copy=False, json=True), ctx)
    doc = json.loads(capsys.readouterr().out)
    assert code == jsonout.EXIT_OK
    assert set(doc) == {"schema", "kind", "path", "bytes", "copied"}
    assert (doc["schema"], doc["kind"], doc["bytes"], doc["copied"]) == (1, "bundle", 9, True)
    assert open(doc["path"]).read() == "# bundle\n"


def test_bundle_verb_no_copy_skips_the_clipboard_and_ends_with_the_path(
    ctx_factory, monkeypatch, capsys
):
    ctx = make_ctx(ctx_factory)
    monkeypatch.setattr(bundle, "build_bundle", lambda c: "# bundle\n")

    def must_not_copy(c, t):
        raise AssertionError("clipboard touched under --no-copy")

    monkeypatch.setattr(bundle, "copy_to_clipboard", must_not_copy)
    code = verbs.bundle_verb(argparse.Namespace(no_copy=True, json=False), ctx)
    assert code == jsonout.EXIT_OK
    last = ctx.console.file.getvalue().strip().splitlines()[-1]
    assert last.startswith("Give this file to your Claude: ")
    assert last.endswith(".md")
    assert capsys.readouterr().out == ""


def test_bundle_verb_write_failure_is_an_error_card(ctx_factory, monkeypatch):
    ctx = make_ctx(ctx_factory)
    (ctx.state_dir() / "bundles").write_text("blocker")
    monkeypatch.setattr(bundle, "build_bundle", lambda c: "x")
    assert verbs.bundle_verb(argparse.Namespace(no_copy=True, json=False), ctx) == 1


def test_logs_verb_json_is_one_masked_document(ctx_factory, capsys):
    ctx = make_ctx(ctx_factory, run=Router("leak CANARYONE"))
    code = verbs.logs_verb(argparse.Namespace(service="qdrant", lines=10, json=True), ctx)
    doc = json.loads(capsys.readouterr().out)
    assert code == 0
    assert (doc["schema"], doc["kind"]) == (1, "logs")
    assert "CANARYONE" not in doc["text"] and "set (length 9)" in doc["text"]


# --- masking before serialising, before truncating, and wherever a key appears ------


def echo_everywhere(ctx_factory, secret, tmp_env_name="NEO4J_PASSWORD"):
    """A bundle for a ctx whose known secret is echoed into a card's output tail and a log."""
    from installer.engine import cards
    from installer.errors import Evidence

    ctx = ctx_factory(run=Router(f"auth failed for {secret}"))
    (ctx.repo_root / "mcp").mkdir(parents=True)
    (ctx.repo_root / "mcp" / ".env").write_text(f"{tmp_env_name}={secret}\n")
    err = SetupError(
        "EMB-31",
        "compose failed",
        "fix it",
        evidence=Evidence("docker compose up", 1, f"neo4j | auth failed for {secret}"),
    )
    cards.record(ctx.state_dir(), err, flow="start", at="2026-12-05T12:00:00+00:00")
    assert secret in bundle.secret_values(ctx)
    return ctx


@pytest.mark.parametrize(
    "secret, fragment",
    [
        ('pa"ssCANARYQ', "ssCANARYQ"),
        ("pa\\ssCANARYB", "ssCANARYB"),
        ("p\u00e4ssCANARYU", "ssCANARYU"),
    ],
)
def test_known_secret_never_leaks_in_any_json_spelling(ctx_factory, secret, fragment):
    ctx = echo_everywhere(ctx_factory, secret)
    text = build(ctx)
    assert fragment not in text
    for spelling in (
        secret,
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
    ):
        assert spelling not in text
    assert fragment not in bundle.logs_text(ctx, service=None, lines=5)


def test_secret_straddling_the_reason_cut_leaks_no_prefix(ctx_factory):
    secret = "CANARYTRUNCATEDSECRET1"
    assert len(secret) == 22
    err = "Error response from daemon: " + "x" * 160 + f" {secret} more"
    ctx = ctx_factory(run=Router(compose_rc=1, compose_err=err))
    (ctx.repo_root / "consumer").mkdir(parents=True)
    (ctx.repo_root / "consumer" / ".env").write_text(f"ARANGO_ROOT_PASSWORD={secret}\n")
    for text in (build(ctx), bundle.logs_text(ctx, service="arango", lines=5)):
        assert "CANARYTR" not in text
        assert "(couldn't read:" in text


def test_unlisted_key_value_nested_inside_a_string_is_masked():
    for text in (
        '{"output_tail": "arango | PASSWORD=CANARYNEST"}',
        'level=info msg="connecting with password=CANARYNEST now"',
        '{"detail": "{\\"password\\": \\"CANARYNEST\\"}"}',
        "{'cmd': 'curl -H api_token: CANARYNEST'}",
    ):
        assert "CANARYNEST" not in bundle.mask(text, []), text


def test_status_failure_reason_is_masked_in_both_status_and_wiring(ctx_factory):
    ctx = make_ctx(ctx_factory)
    deps = make_deps(Recorder(state=UP))

    def boom(_console):
        raise RuntimeError(
            "connect failed " + "x" * 150 + " http://root:CANARYNEST@a:8529 token=CANARYNEST"
        )

    deps["detect_state"] = boom
    text = bundle.build_bundle(ctx, deps=deps)
    assert "CANARYNEST" not in text
    assert text.count("(couldn't read:") >= 2  # the Status section and the Claude wiring one


@pytest.mark.parametrize(
    "text, hidden",
    [
        ("password: CANARY WORDTWO", ("CANARY", "WORDTWO")),
        ("PASSWORD=CANARY,TAIL", ("CANARY", "TAIL")),
        ("PASSWORD=CANARY}TAIL", ("CANARY", "TAIL")),
        ('PASSWORD=CAN"ARY', ("CAN", "ARY")),
        ("api-key: CANARY", ("CANARY",)),
        ("X-Api-Key: CANARY", ("CANARY",)),
        ("Authorization: Basic CANARY", ("CANARY",)),
        ("Authorization: Token CANARY", ("CANARY",)),
        ("https://CANARYTOK@host/x.git", ("CANARYTOK",)),
        ("http://u:CAN/ARY@h", ("CAN/ARY", "ARY")),
        ("http://me@x.com:CANARY@h", ("CANARY",)),
        ("DB_PASS=CANARY", ("CANARY",)),
        ("--server.password CANARY", ("CANARY",)),
    ],
)
def test_unlisted_secret_shapes_and_boundaries_leak_nothing(text, hidden):
    out = bundle.mask(text, [])
    assert not [w for w in hidden if w in out], out


def test_masking_keeps_what_is_not_secret():
    assert bundle.mask("PASSWORD=\nNEXT=fine", []) == "PASSWORD=\nNEXT=fine"
    assert bundle.mask('{"QDRANT_API_KEY": null, "n": 1}', []) == '{"QDRANT_API_KEY": null, "n": 1}'
    assert bundle.mask("https://github.com/org/repo@v1", []) == "https://github.com/org/repo@v1"
    assert '"QDRANT_API_KEY": null' in bundle._json({"QDRANT_API_KEY": None, "T": True, "N": 3}, [])


def test_data_under_a_secret_key_is_masked_before_serialising():
    doc = {"QDRANT_API_KEY": "CANARYDATA", "nested": {"my_token": ["CANARYONE"], "ok": "fine"}}
    out = json.loads(bundle._json(doc, [])[len("```json\n") : -len("\n```")])
    assert out["QDRANT_API_KEY"] == "set (length 10)"
    assert out["nested"] == {"my_token": ["set (length 9)"], "ok": "fine"}


NESTED = {"password": {"value": "CANARYNEST", "inner": [{"x": "CANARYDEEP"}]}}


def test_a_dict_under_a_secret_key_is_masked_all_the_way_down():
    """R38: a dict under a secret-named key inherits the flag, as a list already does."""
    text = json.dumps(bundle._mask_data(NESTED, []))
    assert "CANARYNEST" not in text and "CANARYDEEP" not in text
    assert "set (length 10)" in text


def test_a_nested_secret_in_a_client_record_never_reaches_the_bundle(ctx_factory):
    """The same nesting, end to end: the client record is read into the Claude wiring
    section, serialised by `_json`, and its fenced JSON is parsed and masked again."""
    from installer import mcp_clients

    ctx = make_ctx(ctx_factory)
    record = {"claude-code": {"version": "1.0", "auth": NESTED}}
    mcp_clients.clients_path(env=ctx.env, home=ctx.home).write_text(json.dumps(record))
    text = build(ctx)
    assert "CANARYNEST" not in text and "CANARYDEEP" not in text
    assert "claude-code" in text  # the record did reach the bundle
    for block in json_blocks(text):
        json.loads(block)


def test_the_folders_in_the_client_record_are_shown_without_the_home_folder(ctx_factory):
    """Each entry names the clones that answered (#173), and those are the person's folders."""
    from installer import mcp_clients

    ctx = make_ctx(ctx_factory)
    for server in (ctx.home / "tools" / "embeddington", ctx.repo_root, "/Users/someone/clone"):
        mcp_clients.record_client("claude-ai", "1", server=server, env=ctx.env, home=ctx.home)
    text = build(ctx)
    [wiring] = [b for b in map(json.loads, json_blocks(text)) if "clients" in b]
    servers = wiring["clients"]["claude-ai"]["servers"]
    assert list(servers) == ["~/tools/embeddington", str(ctx.repo_root), "/Users/<user>/clone"]
    assert str(ctx.home) not in text and "someone" not in text


def test_env_comment_forms_both_land_on_the_secrets_list(ctx_factory):
    ctx = ctx_factory(run=Router("arango | echo CANARYC"))
    (ctx.repo_root / "consumer").mkdir(parents=True)
    (ctx.repo_root / "consumer" / ".env").write_text(
        'ARANGO_ROOT_PASSWORD=CANARYC # note\nOTHER_TOKEN="CANARYD" # why\n'
    )
    found = bundle.secret_values(ctx)
    assert {"CANARYC", "CANARYC # note", "CANARYD"} <= set(found)
    text = build(ctx)
    assert "CANARYC" not in text and "CANARYD" not in text


def journal_ctx(ctx_factory):
    ctx = make_ctx(ctx_factory)
    (ctx.state_dir() / "run.log").write_text("password=CANARYZ\n")
    return ctx


def test_the_final_pass_alone_masks(ctx_factory, monkeypatch):
    monkeypatch.setattr(bundle, "_mask_section", lambda body, secrets: body)
    assert "CANARYZ" not in build(journal_ctx(ctx_factory))


def test_the_per_section_pass_alone_masks(ctx_factory, monkeypatch):
    monkeypatch.setattr(bundle, "_mask_whole", lambda text, secrets: text)
    assert "CANARYZ" not in build(journal_ctx(ctx_factory))


def test_secret_values_reads_the_environment(ctx_factory):
    ctx = ctx_factory(env={"SOME_API_KEY": "CANARYTHREE"})
    assert bundle.secret_values(ctx) == ["CANARYTHREE"]


def test_the_bundles_folder_is_private(ctx_factory):
    ctx = make_ctx(ctx_factory)
    path = bundle.write_bundle(ctx, "x")
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_feed_stdin_really_delivers_the_text():
    import sys

    assert bundle._feed_stdin([sys.executable, "-c", "import sys; sys.stdin.read()"], "hi") is True
    assert bundle._feed_stdin([sys.executable, "-c", "import sys; sys.exit(3)"], "hi") is False


def test_logs_human_output_is_one_line_per_log_line(ctx_factory):
    ctx = make_ctx(ctx_factory, run=Router("line [bold]x[/bold]"))
    code = verbs.logs_verb(argparse.Namespace(service=None, lines=5, json=False), ctx)
    shown = ctx.console.file.getvalue().splitlines()
    assert code == 0
    assert "== qdrant ==" in shown and "qdrant: line [bold]x[/bold]" in shown
    assert len(shown) >= 8
    assert "⏎" not in "".join(shown)


def test_logs_with_every_service_unreadable_is_an_error_card(ctx_factory, capsys):
    down = make_ctx(ctx_factory, run=Router(compose_error=OSError("no docker")))
    args = argparse.Namespace(service=None, lines=5, json=False)
    assert verbs.logs_verb(args, down) == 1
    assert "EMB-21" in down.console.file.getvalue()
    from installer.engine import cards

    assert cards.recent_cards(down.state_dir())[0]["code"] == "EMB-21"
    as_json = argparse.Namespace(service="embed", lines=5, json=True)
    assert verbs.logs_verb(as_json, down) == 1
    doc = json.loads(capsys.readouterr().out)
    assert (doc["schema"], doc["kind"], doc["error"]["code"]) == (1, "logs", "EMB-21")


def test_logs_with_one_service_readable_still_exits_0(ctx_factory):
    class OneUp(Router):
        def __call__(self, cmd, **kw):
            if cmd[-1] == "arango":
                return super().__call__(cmd, **kw)
            return RunResult(1, "", "service not running")

    ctx = make_ctx(ctx_factory, run=OneUp("fine"))
    assert verbs.logs_verb(argparse.Namespace(service=None, lines=5, json=False), ctx) == 0
    shown = ctx.console.file.getvalue()
    assert "arango: fine" in shown and "(couldn't read: service not running)" in shown


# --- round 2: valid JSON, linear time, numbers, spellings ----------------------------


def json_blocks(text):
    import re

    return re.findall(r"```json\n(.*?)\n```", text, re.S)


def test_every_json_block_stays_valid_when_colon_secrets_are_masked(ctx_factory):
    from installer.engine import cards
    from installer.errors import Evidence

    ctx = make_ctx(ctx_factory)
    tails = [
        "arango | password: CANARYC rest",
        "GET / Authorization: Basic CANARYB",
        "curl -H api-key: CANARYK",
        "line one\nline two password: CANARYM\nline three",
    ]
    for i, tail in enumerate(tails):
        err = SetupError("EMB-31", "failed", "fix", evidence=Evidence("docker compose up", 1, tail))
        cards.record(ctx.state_dir(), err, flow="start", at=f"2026-12-05T12:00:0{i}+00:00")
    deps = make_deps(Recorder(state=UP))

    def boom(_console):
        raise RuntimeError("connect failed, api-key: CANARYSC")

    deps["detect_state"] = boom
    text = bundle.build_bundle(ctx, deps=deps)
    blocks = json_blocks(text)
    assert len(blocks) >= 6
    for block in blocks:
        json.loads(block)
    for word in ("CANARYC", "CANARYB", "CANARYK", "CANARYM", "CANARYSC"):
        assert word not in text
    assert "set (length 8)" in text  # CANARYSC


def test_masked_colon_values_are_not_masked_again():
    once = bundle.mask("x password: CANARYC rest", [])
    assert once == "x password: set (length 12)"
    assert bundle.mask(once, []) == once
    wrapped = '{"a": "password: set (length 7)", "b": 1}'
    assert bundle.mask(wrapped, []) == wrapped


@pytest.mark.parametrize(
    "make_text",
    [
        lambda n: "a" * n,
        lambda n: "0123456789abcdef" * (n // 16),
        lambda n: "password=X\n" * (n // 11),
        lambda n: "http://" + "a" * n,
        lambda n: "-- " * (n // 3),
        lambda n: " " * n + "=",
    ],
    ids=["letters", "hex", "repeated-keys", "long-url", "dashes", "spaces"],
)
def test_mask_runs_in_linear_time(make_text):
    import time

    text = make_text(PERF_SIZE)
    start = time.process_time()
    bundle.mask(text, [])
    assert time.process_time() - start < 2


def test_env_parsing_is_linear_on_a_long_whitespace_line(tmp_path):
    import time

    path = tmp_path / ".env"
    path.write_text("KEY=" + "a b " * (PERF_SIZE // 4) + "\n")
    start = time.process_time()
    list(bundle._pairs_from_env_file(path))
    assert time.process_time() - start < 2


def test_numbers_under_a_secret_key_are_masked():
    out = bundle._json({"PASSWORD": 83920174, "limit": 5, "ok": True, "n": None}, [])
    assert json.loads(out[len("```json\n") : -len("\n```")]) == {
        "PASSWORD": "set (length 8)",
        "limit": 5,
        "ok": True,
        "n": None,
    }
    assert bundle.mask("password: 83920174", []) == "password: set (length 8)"


def test_a_literal_does_not_hide_the_rest_of_an_unquoted_value():
    for text in ("password: true, CANARYPL", "api_token: 1234, user CANARYPL2"):
        assert "CANARYPL" not in bundle.mask(text, [])
    plain = '{"QDRANT_API_KEY": null, "has_token": false}'
    assert bundle.mask(plain, []) == plain


def test_numeric_known_values_keep_json_valid_and_match_whole_numbers(ctx_factory):
    ctx = make_ctx(ctx_factory, env={"MAX_TOKENS": "12000", "DB_PASSWORD": "83920174"})
    found = bundle.secret_values(ctx)
    assert "12000" in found and "83920174" in found
    block = bundle._json({"limit": 12000, "pin": 83920174, "ratio": 12000.5, "n": 7}, found)
    assert json.loads(block[len("```json\n") : -len("\n```")]) == {
        "limit": "set (length 5)",
        "pin": "set (length 8)",
        "ratio": 12000.5,
        "n": 7,
    }
    assert bundle.mask("took 12000 ms", found) == "took set (length 5) ms"
    assert bundle.mask("took 12000ms", found) == "took set (length 5)ms"
    assert bundle.mask("v120001 and 12000.5 and x12000", found) == "v120001 and 12000.5 and x12000"
    text = bundle.build_bundle(ctx, deps=make_deps(Recorder(state=UP)))
    for blk in json_blocks(text):
        json.loads(blk)
    assert "83920174" not in text


def test_a_four_digit_numeric_secret_echoed_bare_in_a_log_is_masked(ctx_factory):
    ctx = make_ctx(ctx_factory, env={"PIN_TOKEN": "4821"}, run=Router("pin is 4821 ok"))
    text = build(ctx)
    assert "4821" not in text
    assert "pin is set (length 4) ok" in text


def test_unclosed_quotes_are_bounded_by_the_line_and_never_remasked(ctx_factory):
    from installer.engine import cards
    from installer.errors import Evidence

    ctx = make_ctx(ctx_factory, run=Router('log line with a stray " quote'))
    (ctx.state_dir() / "run.log").write_text('note: api_token: "abc\nnext line\n')
    for i, tail in enumerate(
        [
            'arango | password: "CANARYUQ',
            "embed | token: 'CANARYUA",
            'x api_key: "CANARYU3',
        ]
    ):
        err = SetupError("EMB-31", "failed", "fix", evidence=Evidence("docker compose up", 1, tail))
        cards.record(ctx.state_dir(), err, flow="start", at=f"2026-12-05T12:00:0{i}+00:00")
    text = build(ctx)
    heads = [line[3:] for line in text.splitlines() if line.startswith("## ")]
    assert heads == SECTIONS
    for block in json_blocks(text):
        json.loads(block)
    for word in ("CANARYUQ", "CANARYUA", "CANARYU3"):
        assert word not in text
    assert text.count("set (length 8)") >= 3


def test_a_known_value_does_not_hide_the_unlisted_rest_of_a_secret_value():
    known = ["CANARYKNOWN"]
    out = bundle.mask("password: CANARYKNOWN CANARYUNLISTED", known)
    assert "CANARYKNOWN" not in out and "CANARYUNLISTED" not in out
    out = bundle.mask("PASSWORD=CANARYKNOWN,CANARYUNL", known)
    assert "CANARYKNOWN" not in out and "CANARYUNL" not in out
    once = bundle.mask("a PASSWORD=CANARYKNOWN,CANARYUNL b password: CANARYKNOWN x", known)
    assert bundle.mask(once, known) == once


@pytest.mark.parametrize(
    "text, word",
    [
        ("1http://u:CANARYU1@h", "CANARYU1"),
        ("x.https://CANARYU2@h", "CANARYU2"),
        ("-postgres://u:CANARYU3@h", "CANARYU3"),
    ],
)
def test_urls_glued_to_other_characters_are_masked(text, word):
    assert word not in bundle.mask(text, [])


@pytest.mark.parametrize(
    "make_text",
    [lambda n: "a1" * (n // 2), lambda n: "a://" * (n // 4), lambda n: "https://h/x," * (n // 12)],
    ids=["scheme-run", "glued-schemes", "glued-urls"],
)
def test_url_scan_is_linear(make_text):
    import time

    start = time.process_time()
    bundle.mask(make_text(PERF_SIZE), [])
    assert time.process_time() - start < 2


# --- URLs: every credential run.log hides, the bundle hides (#187) ---------------------
#
# The shared tables in tests/test_install_sh.py hold run.log's two redactors to one
# reading. The bundle masks run.log's reading (runlog.userinfo_spans) and its own, so one
# mask call hides at least what each one hides. A URL's whole userinfo goes, user
# included: a token can sit where the user name goes.

_SHARED_ROWS = [
    row[0]
    for table in (
        shared._URL_CREDENTIALS,
        shared._HIDDEN_ON_PURPOSE,
        shared._KNOWN_LIMITS,
        shared._LAUNCHER_COUNTS_BYTES,
    )
    for row in table
] + shared._NO_CREDENTIALS
_LABEL = re.compile(r"set \(length (\d+)\)")


def _hidden_by_bundle(line):
    """The positions of ``line`` that ``bundle.mask(line, [])`` hides.

    The line holds no label and no known value is given, so the output is the line with
    each hidden span replaced by ``set (length N)``, N being the span's length: walking
    the two together gives each span back.
    """
    assert "set (length" not in line
    out, hidden, pos, done = bundle.mask(line, []), set(), 0, 0
    for label in _LABEL.finditer(out):
        kept = out[done : label.start()]
        assert line.startswith(kept, pos), (line, out)
        pos += len(kept)
        size = int(label.group(1))
        hidden.update(range(pos, pos + size))
        pos, done = pos + size, label.end()
    assert line[pos:] == out[done:], (line, out)
    return hidden


def _positions(spans):
    return {i for start, end in spans for i in range(start, end)}


@pytest.mark.parametrize(
    "text, expected",
    [
        # A token-only userinfo, then a later @: a git ref, a query.
        (
            "git+https://CANARYTOK@github.com/org/repo.git@v1.0",
            "git+https://set (length 9)@github.com/org/repo.git@v1.0",
        ),
        ("https://CANARYTOK@host.example/a?x=y@z", "https://set (length 9)@host.example/a?x=y@z"),
        # A credentialed URL glued straight after one without.
        (
            "https://h.example/x,https://u:CANARYPW@pypi.example/s",
            "https://h.example/x,https://set (length 10)@pypi.example/s",
        ),
        # A token sent as the user name: GitHub's token-as-user form.
        ("https://CANARYTOK:x-oauth-basic@github.com", "https://set (length 23)@github.com"),
        # A password holding a no-break space: only an ASCII space ends a URL in run.log.
        ("https://u:CANARY\u00a0CANARY@h.example/x", "https://set (length 15)@h.example/x"),
    ],
    ids=["later-at-ref", "later-at-query", "glued", "token-as-user", "nbsp"],
)
def test_the_url_shapes_run_log_hides_are_masked(text, expected):
    out = bundle.mask(text, [])
    assert "CANARY" not in out
    assert out == expected


@pytest.mark.parametrize(
    "text",
    [
        "https://u:CANARY CANARY@h.example/x",
        "https://u:CANARY\tCANARY@h.example/x",
        "https://CANARY/CANARY@h.example/x",
    ],
    ids=["space", "tab", "token-slash"],
)
def test_a_password_with_a_space_or_a_token_with_a_slash_still_shows(text):
    """Documented limits, in run.log too (docs/commands.md): an ASCII space ends a URL, and
    a token holding a raw / reads as a host and a path. Pinned, so a change is a decision."""
    assert bundle.mask(text, []) == text


@pytest.mark.parametrize(
    "line, secret, kept",
    shared._URL_CREDENTIALS,
    ids=[str(n) for n in range(len(shared._URL_CREDENTIALS))],
)
def test_the_shared_url_credentials_are_masked(line, secret, kept):
    assert secret not in bundle.mask(line, [])


# Lines of _NO_CREDENTIALS that the bundle masks anyway, with what it prints. The
# bundle's own URL reading needs no scheme, so 10:30://x@y reads as a URL whose userinfo
# is x. It always masked that, and a mask call never hides less than it did.
_MASKED_ANYWAY = {"10:30://x@y": "10:30://set (length 1)@y"}


@pytest.mark.parametrize("line", shared._NO_CREDENTIALS)
def test_the_shared_lines_without_credentials_come_out_unchanged(line):
    assert bundle.mask(line, []) == _MASKED_ANYWAY.get(line, line)


@pytest.mark.parametrize("line", _SHARED_ROWS)
def test_the_bundle_hides_all_run_log_hides_on_every_shared_row(line):
    """Each position run.log hides (runlog.userinfo_spans), one mask call hides: so does
    every CANARY in _HIDDEN_ON_PURPOSE and _KNOWN_LIMITS that run.log hides."""
    assert _positions(runlog.userinfo_spans(line)) <= _hidden_by_bundle(line)


@pytest.mark.parametrize("line, hidden, kept", shared._HIDDEN_ON_PURPOSE)
def test_a_port_and_a_later_at_are_hidden_as_in_run_log(line, hidden, kept):
    assert hidden not in bundle.mask(line, [])


# What the bundle prints for each _KNOWN_LIMITS row, in the same order. Its own reading
# hides more than run.log there: past a raw @ in a password, and a :// password of any
# length. The rest are limits here too.
_KNOWN_LIMITS_IN_THE_BUNDLE = [
    "https://u:CANARY CANARY@h.example/x",
    "https://CANARY/CANARY@h.example/x",
    "https://CANARY/x:CANARY@h.example/x",
    "https://set (length 17)@h.example/x",
    "https://set (length 259)@h.example/x",
    "https://set (length 269)@h.example/p",
]


@pytest.mark.parametrize(
    "line, printed",
    [
        (row[0], printed)
        for row, printed in zip(shared._KNOWN_LIMITS, _KNOWN_LIMITS_IN_THE_BUNDLE, strict=True)
    ],
    ids=[str(n) for n in range(len(shared._KNOWN_LIMITS))],
)
def test_the_known_limits_print_as_pinned_in_the_bundle(line, printed):
    assert bundle.mask(line, []) == printed


def test_the_bundle_hides_all_run_log_hides_on_generated_lines():
    """The lines nobody thought of, seeded (tests/test_install_sh.py): every position
    run.log hides, one mask call hides."""
    for line in shared._generated_lines():
        assert _positions(runlog.userinfo_spans(line)) <= _hidden_by_bundle(line), line


def test_the_bundle_still_hides_every_url_secret_it_hid_before():
    """The bundle's URL spans hold every span of the reading it had before
    (`_url_secret_spans`), so dropping that reading, which hides more than run.log's in
    places, fails here."""
    for line in _SHARED_ROWS + shared._generated_lines():
        before = _positions(bundle._url_secret_spans(line))
        assert before <= _positions(bundle._url_spans(line)), line
        assert before <= _hidden_by_bundle(line), line


def test_masking_a_masked_url_changes_nothing():
    """Short of `mask`'s one exception: a URL whose userinfo held a masked value with a
    space in it. run.log's reading ends a URL only at an ASCII space, so it masks a
    userinfo holding a no-break space, and a second pass may read past the label and mask
    more. Those lines are left out; every other line must come out the same."""
    left_out = 0
    for line in _SHARED_ROWS + shared._generated_lines():
        once = bundle.mask(line, [])
        if any(line[i].isspace() for i in _hidden_by_bundle(line)):
            left_out += 1
            continue
        assert bundle.mask(once, []) == once, line
    assert left_out < 50  # a handful: the rule holds for the rest


def test_a_label_never_brings_a_long_password_into_run_logs_reach():
    """run.log reads a password holding :// for 256 characters, and this one is longer, so
    neither reading masks it, though the key layer masks the value inside it. That label
    is shorter than the 250 characters it hides: a second pass reading through it would
    find the password in reach and mask more."""
    line = "https://'<--://password=" + "x" * 250 + "\u00a0@h.example/x"
    once = bundle.mask(line, [])
    assert once == "https://'<--://password=set (length 250)\u00a0@h.example/x"
    assert bundle.mask(once, []) == once


def test_a_password_after_a_label_is_still_masked():
    """Where a label follows the ://, the whole userinfo starts inside it, so that span is
    dropped. The password alone must still go, as it always did."""
    assert bundle.mask("x://set (length 5):CANARY@h", []) == "x://set (length 5):set (length 6)@h"


@pytest.mark.parametrize(
    "text, expected",
    [
        (
            "a://p/q,b://set (length 3):x,https://u:CANARY@h",
            "a://p/q,b://set (length 3):x,https://set (length 8)@h",
        ),
        (
            "a://p/q,b://set (length 3)@b:x,https://u:CANARY@h",
            "a://p/q,b://set (length 3)@b:x,https://set (length 8)@h",
        ),
    ],
    ids=["colon-after-label", "at-after-label"],
)
def test_a_url_after_a_label_is_masked_as_run_log_masks_it(text, expected):
    """On text that already holds a label, run.log's reading of the copy runs through the
    label and is left out, and the URLs it ran over go unread with it. Read on the raw
    text as well, where a label's spaces end every userinfo, the later URL is masked."""
    assert "CANARY" not in runlog.redact_urls(text)
    assert bundle.mask(text, []) == expected


def test_known_values_are_masked_in_their_json_spellings():
    quote = 'pa"ssCANARYS'
    assert bundle.mask('{"x": "pa\\"ssCANARYS"}', [quote]) == '{"x": "set (length 12)"}'
    assert "CANARYS" not in bundle.mask('{"x": "p\\u00e4ssCANARYS"}', ["pässCANARYS"])
    assert "CANARYS" not in bundle.mask("p\\\\ssCANARYS", ["p\\ssCANARYS"])


# --- round 4: spans on the original text, so no layer can split or shield another ------

PASSPHRASE = "CANARYALPHA CANARYBETA CANARYGAMMA"
PASSPHRASE_WORDS = ("CANARYALPHA", "CANARYBETA", "CANARYGAMMA")
SHOWN = f"set (length {len(PASSPHRASE)})"


@pytest.mark.parametrize(
    "text, expected",
    [
        (f"ARANGO_ROOT_PASSWORD={PASSPHRASE}", f"ARANGO_ROOT_PASSWORD={SHOWN}"),
        (f"arangosh --server.password {PASSPHRASE} --x", f"arangosh --server.password {SHOWN} --x"),
        (
            f"+ export 'ARANGO_ROOT_PASSWORD={PASSPHRASE}'",
            f"+ export 'ARANGO_ROOT_PASSWORD={SHOWN}'",
        ),
        (f"password: {PASSPHRASE}", f"password: {SHOWN}"),
        (f"sent Bearer {PASSPHRASE} ok", f"sent Bearer {SHOWN} ok"),
    ],
    ids=["equals", "flag", "set-x-export", "colon", "bearer"],
)
def test_a_known_passphrase_is_masked_whole_after_any_key(text, expected):
    out = bundle.mask(text, [PASSPHRASE])
    assert out == expected
    assert bundle.mask(out, [PASSPHRASE]) == out


def test_the_brief_set_x_trace_leaks_no_word():
    out = bundle.mask("+ export 'ARANGO_ROOT_PASSWORD=CANARYS1 CANARYS2'", ["CANARYS1 CANARYS2"])
    assert out == "+ export 'ARANGO_ROOT_PASSWORD=set (length 17)'"


def test_a_known_passphrase_in_a_json_leaf_is_masked_whole():
    block = bundle._json({"output_tail": f"env: ARANGO_ROOT_PASSWORD={PASSPHRASE}"}, [PASSPHRASE])
    doc = json.loads(block[len("```json\n") : -len("\n```")])
    assert doc == {"output_tail": f"env: ARANGO_ROOT_PASSWORD={SHOWN}"}


def test_a_known_passphrase_leaks_no_word_anywhere_in_the_bundle(ctx_factory):
    from installer.engine import cards
    from installer.errors import Evidence

    log = f"env ARANGO_ROOT_PASSWORD={PASSPHRASE} then arangosh --server.password {PASSPHRASE} --x"
    ctx = ctx_factory(run=Router(log))
    (ctx.repo_root / "consumer").mkdir(parents=True)
    (ctx.repo_root / "consumer" / ".env").write_text(f'ARANGO_ROOT_PASSWORD="{PASSPHRASE}"\n')
    ctx.state_dir().mkdir(parents=True, exist_ok=True)
    (ctx.state_dir() / "run.log").write_text(f"+ export 'ARANGO_ROOT_PASSWORD={PASSPHRASE}'\n")
    tail = f"env: ARANGO_ROOT_PASSWORD={PASSPHRASE}\narangosh --server.password {PASSPHRASE}"
    err = SetupError("EMB-31", "failed", "fix", evidence=Evidence("docker compose up", 1, tail))
    cards.record(ctx.state_dir(), err, flow="start", at="2026-12-05T12:00:00+00:00")
    assert PASSPHRASE in bundle.secret_values(ctx)
    text = build(ctx)
    logs = bundle.logs_text(ctx, service=None, lines=5)
    for block in json_blocks(text):
        json.loads(block)
    for word in PASSPHRASE_WORDS:
        assert word not in text and word not in logs
    assert text.count(SHOWN) >= 9  # journal, 2 per service log, 2 in the card
    assert logs.count(SHOWN) == 6


@pytest.mark.parametrize(
    "text, expected",
    [
        ("password: CANARYKNOWN CANARYUNLISTED", "password: set (length 26)"),
        ("PASSWORD=CANARYKNOWN,CANARYUNL", "PASSWORD=set (length 21)"),
        ("x PASSWORD=CANARYKNOWN,CANARYUNL y", "x PASSWORD=set (length 21) y"),
    ],
)
def test_a_known_head_never_shields_an_unlisted_tail(text, expected):
    out = bundle.mask(text, ["CANARYKNOWN"])
    assert out == expected
    assert bundle.mask(out, ["CANARYKNOWN"]) == out


@pytest.mark.parametrize(
    "known, before, after",
    [
        ("xCANARYHEAD:my_key=CANARYTAIL", "log: ", " ok"),
        ("CANARYP1://u:CANARYP2@h", "x ", " y"),
        ("CANARYT0://CANARYT1@h", "x ", " y"),
        ("CANARYB0 Bearer CANARYB1", "x ", " y"),
        ("CANARYF0 --token CANARYF1", "run ", " now"),
    ],
    ids=["key=", "url-user-pass", "url-token", "bearer", "flag"],
)
def test_a_known_value_holding_a_trigger_is_masked_whole(known, before, after):
    out = bundle.mask(before + known + after, [known])
    assert out == f"{before}set (length {len(known)}){after}"
    assert "CANARY" not in out


def test_a_known_value_holding_a_colon_key_runs_to_the_line_end():
    out = bundle.mask("seen CANARYPRE token:CANARYPOST end\nnext", ["CANARYPRE token:CANARYPOST"])
    assert out == "seen set (length 30)\nnext"


def test_existing_labels_are_never_rewritten():
    once = bundle.mask("PASSWORD=" + "x" * 1234, ["1234"])
    assert once == "PASSWORD=set (length 1234)"
    assert bundle.mask(once, ["1234"]) == once
    once = bundle.mask("PASSWORD=CANARYX token=abcd", ["length"])
    assert once == "PASSWORD=set (length 7) token=set (length 4)"
    assert bundle.mask(once, ["length"]) == once


def test_an_unclosed_quote_stops_at_the_end_of_its_line():
    text = 'password: "CANARYLB1 tail\nembed-1 | GET "/healthz"'
    assert bundle.mask(text, []) == 'password: "set (length 14)\nembed-1 | GET "/healthz"'


@pytest.mark.parametrize(
    "leaf, known",
    [
        ("password: null", []),
        ("api_key: none", []),
        ("x password: {}", []),
        ("token: [] ", []),
        ("ARANGO_ROOT_PASSWORD=", []),
        ("Authorization: ", []),
        ("run --token ", []),
        ("Enter password:\nERROR: denied", []),
        ("password:\tCANARYT\nnext", []),
        ('Authorization: \\"CANARYQ\\"', []),
        ("CANARYKNOWN--token /", ["CANARYKNOWN"]),
        ("pin CANARYPIN4821 x", ["CANARYPIN", "4821"]),
    ],
)
def test_the_text_passes_never_break_or_change_a_json_block(leaf, known):
    block = bundle._json({"tail": leaf, "list": [leaf], "PASSWORD": leaf, "n": 4821}, known)
    once = bundle._mask_section(block, known)
    assert once == block
    assert (
        bundle._mask_whole(f"## Open errors\n\n{once}\n", known) == f"## Open errors\n\n{block}\n"
    )
    shown = bundle.mask(leaf, known)
    doc = json.loads(once[len("```json\n") : -len("\n```")])
    assert doc["tail"] == shown and doc["list"] == [shown]
    assert "CANARY" not in once


def test_a_flag_without_a_value_does_not_shield_the_next_flag():
    out = bundle.mask("arangosh --quiet --server.password CANARYQF --x", [])
    assert out == "arangosh --quiet --server.password set (length 8) --x"


@pytest.mark.parametrize(
    "text, known",
    [
        ("http://me@x.com:CANARY@h", []),
        ("PASSWORD=CANARYONE http://u:CANARYTWO@h Bearer CANARYBEAR --token CANARYF", []),
        ('{"api_key": null, "token": "CANARYQ", "pw": "pa\\"ssCANARYS"}', ['pa"ssCANARYS']),
        ("took 4821ms, pin 4821, v4821, 4821.5", ["4821"]),
        ("a CANARYAB CANARYABC CANARYABCD b", ["CANARYAB", "CANARYABC", "CANARYABCD"]),
        ('password: "CANARYU\nnext "x"', []),
    ],
)
def test_masking_masked_text_changes_nothing(text, known):
    once = bundle.mask(text, known)
    assert "CANARY" not in once
    assert bundle.mask(once, known) == once


@pytest.mark.parametrize(
    "make_text",
    [
        lambda n: ("deadbeef" * 16 + "\n") * (n // 129),
        lambda n: 'token="x" ' * (n // 10),
        lambda n: '{"api_key":"x"},' * (n // 16),
        lambda n: '{"api_key": null}, ' * (n // 19),
        lambda n: 'password: "' + 'a\\"' * (n // 3),
        lambda n: "--a." * (n // 4),
    ],
    ids=["hex-dump", "one-line-quoted-eq", "one-line-json", "one-line-null", "escaped", "flag-run"],
)
def test_mask_runs_in_linear_time_on_one_long_line(make_text):
    import time

    text = make_text(PERF_SIZE)
    start = time.process_time()
    bundle.mask(text, [])
    assert time.process_time() - start < 2


@pytest.mark.parametrize(
    "make_case",
    [
        lambda n: (
            "embed-1 | GET ok CANARYSECRET0042 took 12ms\n" * (n // 44),
            [f"CANARYSECRET{i:04d}" for i in range(200)],
        ),
        lambda n: (
            "took 12000 ms 4821 " * (n // 19),
            ["12000", "4821"] + [str(100000 + i) for i in range(198)],
        ),
    ],
    ids=["200-known-values", "200-numeric-known-values"],
)
def test_known_values_are_found_in_linear_time(make_case):
    import time

    text, secrets = make_case(PERF_SIZE)
    start = time.process_time()
    out = bundle.mask(text, secrets)
    assert time.process_time() - start < 2
    assert "CANARYSECRET" not in out and "12000" not in out and "4821" not in out


def test_the_default_status_deps_get_real_args(ctx_factory, monkeypatch):
    """M-5: the production deps are built with parsed-args-shaped args (yes=False), not
    None: a step that reads ``args.yes`` (the proposal queue does) must not crash."""
    from installer import cli, status

    seen = []

    def production_deps(repo_root, args, run=None, note=None, **_kw):
        seen.append(args)
        return make_deps(Recorder())

    monkeypatch.setattr(cli, "_production_deps", production_deps)
    monkeypatch.setattr(status, "collect_status", lambda deps, **_kw: {"claude": {}})
    ctx = make_ctx(ctx_factory)
    assert bundle.status_document(ctx) == {"claude": {}}
    [args] = seen
    assert isinstance(args, argparse.Namespace) and args.yes is False
