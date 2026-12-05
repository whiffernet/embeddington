"""Tests for the debug bundle and the logs verb: masking is the point.

Secrets here are CANARY words, never key-shaped literals. Nothing touches the real home,
state dir, docker, clipboard or run journal: a routing fake stands in for ``ctx.run`` and
everything lives under ``tmp_path``.
"""

import argparse
import json
import subprocess
from dataclasses import replace

import pytest

from installer import command
from installer.engine import bundle, jsonout, verbs
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.test_cli import Recorder, make_deps
from tests.installer.test_status import UP

SECTIONS = [
    "Versions",
    "Machine",
    "Settings",
    "Status",
    "Pending changes",
    "Open errors",
    "Claude wiring",
    "Run journal",
    "Service logs",
]


class Router:
    """A ``ctx.run`` fake that answers by what was asked, and records every call."""

    def __init__(self, compose_log="", compose_error=None):
        self.calls = []
        self.compose_log = compose_log
        self.compose_error = compose_error

    def __call__(self, cmd, *, cwd=None, env=None, timeout=None, stream=False, stdin_devnull=False):
        self.calls.append({"cmd": list(cmd), "timeout": timeout, "stream": stream})
        if cmd[:3] == ["docker", "compose", "logs"]:
            if self.compose_error is not None:
                raise self.compose_error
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
            run=kw.pop("run", None) or Router("echo CANARYONE at http://u:CANARYTWO@h:6333"),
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


def test_mask_url_password_with_odd_characters_keeps_the_user():
    out = bundle.mask("see http://me:CANARY%40ONE@host:6333/x and x", [])
    assert "CANARY" not in out
    assert "http://me:set (length 12)@host:6333/x" in out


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


# --- the bundle ---------------------------------------------------------------------


def test_bundle_masks_secrets_wherever_they_appear(ctx_factory):
    ctx = make_ctx(ctx_factory)
    text = build(ctx)
    for word in ("CANARYONE", "CANARYTWO", "CANARYTHREE"):
        assert word not in text
    assert "set (length 9)" in text  # CANARYONE / CANARYTWO
    assert "password=set (length 9)" in text  # the run.log line
    assert "http://u:set (length 9)@h:6333" in text  # the URL's user part stays
    # the compose log line that echoed the password still reads, with the value gone
    assert "echo set (length 9)" in text


def test_bundle_sections_in_order(ctx_factory):
    text = build(make_ctx(ctx_factory))
    heads = [line[3:] for line in text.splitlines() if line.startswith("## ")]
    assert heads == SECTIONS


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
    ctx = make_ctx(ctx_factory)
    (ctx.home / ".claude.json").write_text('{"mcpServers": {"other": {"command": "OTHERONE"}}}')
    desktop = ctx.home / "Library" / "Application Support" / "Claude"
    desktop.mkdir(parents=True)
    (desktop / "claude_desktop_config.json").write_text('{"x": "OTHERTWO"}')
    text = build(ctx)
    assert "OTHERONE" not in text and "OTHERTWO" not in text


def test_run_journal_keeps_only_the_last_200_lines(ctx_factory):
    ctx = make_ctx(ctx_factory)
    (ctx.state_dir() / "run.log").write_text("".join(f"line {i}\n" for i in range(500)))
    text = build(ctx)
    assert "line 499" in text and "line 300" in text and "line 299" not in text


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
