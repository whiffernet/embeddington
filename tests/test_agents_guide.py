"""The guide for AI assistants (docs/agents.md), checked against the code it describes.

An assistant follows this page to the letter on somebody's computer, with nothing else to
read. So nothing in it is taken on trust: every command in it is parsed by the program it is
for, and every word it sets in `code` must be something the real documents hold. All of it is
read out of the file, so whatever is added to the guide is checked as well.
"""

import dataclasses
import json
import re
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from installer import cli, command, desktop, disk_room, docker_ladder, docker_probe
from installer.claude_step import WiringResult
from installer.engine import appliers, cards, findings, jsonout, plan, progress, settings
from installer.engine.levels import Level
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeRun, _state_dir_in_tmp, pauses  # noqa: F401 - autouse
from tests.installer.engine.conftest import ctx_factory  # noqa: F401 - the fixtures below use it
from tests.installer.engine.test_apply import (  # noqa: F401 - fixtures
    QUIET,
    answers_main,
    apply,
    box,
    desktop_box,
    waiting_kinds,
)
from tests.installer.engine.test_company_certificate import (  # noqa: F401 - fixtures
    MacRun,
    _untrusted,
    mac,
)
from tests.installer.engine.test_json_purity import (  # noqa: F401 - fixtures
    _nothing_of_this_clone_is_masked_with,
    machine,
    run_json,
    standin,
)
from tests.installer.engine.test_plan import finished, make, rt, with_index
from tests.test_install_sh import _ONE_LINER, _flags, _rig

_ROOT = Path(__file__).resolve().parents[1]
_GUIDE = _ROOT / "docs" / "agents.md"
_ADDRESS = "https://raw.githubusercontent.com/whiffernet/embeddington/main/docs/agents.md"
_RAW = _ADDRESS.removesuffix("docs/agents.md")
_MOST_LINES = 140
# How the guide may name the command: by name, and by its link.
_PROGRAMS = ("embeddington", "~/.local/bin/embeddington")
_FENCE = re.compile(r"^```(\w*)\n(.*?)^```$", re.S | re.M)
_SPAN = re.compile(r"`([^`\n]+)`")
_NAME = re.compile(r"[a-z][a-z_]*(\.[a-z][a-z_]*)*")

# --- reading the guide ----------------------------------------------------------------------


def _text():
    return _GUIDE.read_text(encoding="utf-8")


def _sections(text):
    """Each ``##`` heading without its number, and the text under it."""
    parts = re.split(r"^## (?:\d+\. )?(.+)$", _FENCE.sub("", text), flags=re.M)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def _prose(heading):
    """One section of the guide without its line breaks."""
    return " ".join(_sections(_text())[heading].split())


def _blocks(text, language):
    return [body for lang, body in _FENCE.findall(text) if lang == language]


def _block_commands(text):
    return [line for body in _blocks(text, "bash") for line in body.splitlines() if line.strip()]


def _is_command(span):
    return span.split()[0] in _PROGRAMS and span not in _PROGRAMS


def _commands(text):
    """Every command: each line of a ``bash`` block, and each one named in a sentence."""
    spans = _SPAN.findall(_FENCE.sub("", text))
    return _block_commands(text) + [span for span in spans if _is_command(span)]


def _complaint(line, tmp_path):
    """What the program a command is for says against it, or None when it takes it."""
    if line.startswith(_ONE_LINER):
        rest = line.removeprefix(_ONE_LINER).split()
        if rest[:2] != ["-s", "--"]:
            return "bash would read the options as its own: they go after `-s --`"
        tmp_path.mkdir(parents=True, exist_ok=True)
        asked = _flags(_rig(tmp_path), *rest[2:])
        return None if asked.returncode == 0 else asked.stderr
    program, *args = shlex.split(line)
    if program not in _PROGRAMS:
        return f"nothing here knows how to check {program}"
    try:
        command._parse(args)
    except SystemExit as stopped:
        return f"usage error ({stopped.code})"
    return None


# --- what the code says ---------------------------------------------------------------------


def _names(doc):
    """Every key in a document, at any depth."""
    if isinstance(doc, dict):
        return set(doc).union(*map(_names, doc.values()))
    if isinstance(doc, list):
        return set().union(*map(_names, doc))
    return set()


def _holds(doc, path):
    """Whether ``a.b`` leads somewhere from any place in the document."""
    if isinstance(doc, list):
        return any(_holds(item, path) for item in doc)
    if not isinstance(doc, dict):
        return False
    here = doc
    for key in path:
        if not isinstance(here, dict) or key not in here:
            return any(_holds(value, path) for value in doc.values())
        here = here[key]
    return True


def _plans(ctx_factory, tmp_path):  # noqa: F811
    """The plans of a new Mac, a Mac with nothing to run containers, and an existing install."""
    new_mac = with_index(ctx_factory, platform="darwin", have=("brew", "claude"))
    desktop = tmp_path / "home" / "Library" / "Application Support" / "Claude"
    bare = make(ctx_factory, platform="darwin", have=("brew", "claude"), exists=[desktop])
    linux = make(ctx_factory)
    old = make(ctx_factory, exists=finished(tmp_path))
    return [
        plan.build_install_plan(new_mac, launcher=True, runtimes=[rt()]),
        plan.build_install_plan(bare, launcher=True, runtimes=[]),
        plan.build_install_plan(linux, launcher=False, runtimes=[]),
        plan.build_install_plan(old, launcher=False, runtimes=[rt()]),
    ]


def _raises(code):
    def step(*_args):
        raise SetupError(code, "it didn't work", "do this")

    return step


def _with_a_dead_server(m):
    """An install in good order whose server for Claude doesn't answer; one row is unknown."""
    m.deps["smoke_test_server"] = lambda: ("timeout", "no answer")
    m.deps["largest_release_disk"] = lambda: None
    m.rec.state = dataclasses.replace(m.rec.state, mcp_deps=True, container_free_bytes=None)
    m.deps["detect_state"] = lambda _console: m.rec.state
    return m


@pytest.fixture
def documents(ctx_factory, machine, standin, tmp_path, capfd):  # noqa: F811
    """One of each document the guide has its reader open, printed by the real code."""

    def printed(m, *argv):
        return run_json([*argv, "--json"], m.deps, capfd)[1]

    started = printed(standin, "update", "--background")
    going = printed(standin, "status")
    standin.over()
    over = printed(standin, "status")
    printed(standin, "update", "--background")
    standin.started[-1].kill()
    standin.started[-1].wait()
    killed = printed(standin, "status")
    m = machine()
    printed(m, "propose", "path-entry")
    installed = printed(m, "install", "--answer", "updates=on")
    updated = printed(m, "update")
    waiting = printed(m, "pending")
    checked = [printed(m, "check"), printed(_with_a_dead_server(machine()), "check")]
    broken = machine()
    broken.deps["detect_state"] = _raises("EMB-33")
    checked.append(printed(broken, "check"))
    bundled = printed(m, "bundle", "--no-copy")
    failed = printed(machine(run=FakeRun([RunResult(1, "", "no")])), "stop")
    return {
        "plan": _plans(ctx_factory, tmp_path),
        "started": started,
        "status": [going, over, killed],
        "result": [{"run": {"result": installed}}, {"run": {"result": updated}}],
        "pending": waiting,
        "check": checked,
        "bundle": bundled,
        "card": failed,
    }


# Which documents each section's names may come from. A new section must be added here.
_READS = {
    "Is it installed already?": ("status",),
    "Make a plan": ("plan", "card"),
    "Ask the person, and write down the answers": ("plan",),
    "Start it": ("started", "card"),
    "Look at how it is going": ("started", "status"),
    "Read the result": ("status", "result", "plan"),
    "Hand over what waits": ("pending", "result", "started"),
    "Prove that it works": ("check", "plan"),
    "Upgrade": ("status", "result", "plan"),
    "When something fails": ("card", "check", "result", "bundle"),
    "Never": (),
}
# What else the guide may set in `code`, each with a test of its own or nothing to get wrong.
_ELSEWHERE = {
    "consumer/.env", "script", "expect",  # the "Never" test
    "git pull failed",  # the test of an upgrade without the new code
    "mcp tools", "approve", "warning:", "APPROVE_WITH",  # each has its test
    "/mcp", "embeddington-local",  # the Claude Code test
    "~/.cache/embeddington", "~/embeddington-answers.json",
}  # fmt: skip


def _values(plans):
    """What a plan calls its questions, and every answer it offers."""
    questions = [q for doc in plans for q in doc["questions"]]
    return {q["id"] for q in questions} | {o["value"] for q in questions for o in q["options"]}


def _findings(plans):
    return {f["value"] for doc in plans for f in doc["findings"]}


def _strangers(text, documents):
    """The ``code`` words in the guide that nothing in the code stands behind."""
    plans, statuses = documents["plan"], documents["status"]
    known = _ELSEWHERE | set(_PROGRAMS) | {"true", "false", "null"}
    known |= {str(code) for name, code in vars(jsonout).items() if name.startswith("EXIT_")}
    known |= {doc["run"]["state"] for doc in statuses}
    known |= {str(level) for level in Level} | {findings.WARN}
    known |= set(progress.INSTALL_STEPS) | set(progress.UPDATE_STEPS)
    known |= {documents["started"]["kind"]} | _values(plans)
    out = []
    for heading, body in _sections(text).items():
        docs = [documents[name] for name in _READS[heading]]
        fields = set().union(*map(_names, docs))
        for span in _SPAN.findall(body):
            if span in known or span in fields or _is_command(span) or span.startswith("--"):
                continue
            path = span.split(".")
            if _NAME.fullmatch(span) and len(path) > 1 and any(_holds(d, path) for d in docs):
                continue
            out.append(f"{heading}: {span}")
    return out


# --- the tests ------------------------------------------------------------------------------


def test_the_guide_is_short_enough_to_be_read_whole():
    assert len(_text().splitlines()) <= _MOST_LINES


def test_every_command_in_the_guide_is_one_the_programs_take(tmp_path):
    commands = _commands(_text())
    assert len(commands) >= 8, f"found too few commands to trust: {commands}"
    wrong = {
        line: said
        for number, line in enumerate(commands)
        if (said := _complaint(line, tmp_path / str(number)))
    }
    assert not wrong


@pytest.mark.parametrize(
    "line",
    [
        f"{_ONE_LINER} -s -- --plan",
        f"{_ONE_LINER} --plan --json",
        f"{_ONE_LINER} -s -- --background",
        f"{_ONE_LINER} -s -- --unattended",
        "embeddington update --in-background",
        "embeddington install --background --json",
        "embeddington watch",
        "docker ps",
    ],
)
def test_the_command_check_refuses_what_the_programs_refuse(line, tmp_path):
    assert _complaint(line, tmp_path)


def test_only_the_person_gets_the_commands_that_decide_or_delete():
    """What stands in a block is for the assistant to run."""
    text = _text()
    for line in _block_commands(text):
        assert not re.search(r"approve|reject|uninstall|--yes|--really|--force", line), line
    assert "`approve_with` as given" in _prose("Hand over what waits")
    assert not [line for line in _commands(text) if "approve" in line]


def test_every_name_in_the_guide_is_in_a_document_the_code_makes(documents):
    assert not _strangers(_text(), documents)


def test_the_name_check_finds_a_name_nobody_uses(documents):
    planted = {
        "Make a plan": "`suggestions`",
        "Read the result": "`run.outcome`",
        "Look at how it is going": "`images`",
        "Hand over what waits": "`preview.reason`",
    }
    text = "".join(f"## 1. {heading}\n\n{span}\n" for heading, span in planted.items())
    assert _strangers(text, documents) == [f"{h}: {s.strip('`')}" for h, s in planted.items()]


def test_every_section_says_which_documents_it_reads():
    assert list(_sections(_text())) == list(_READS)


def test_the_long_steps_are_real_steps_of_an_install():
    said = re.search(r"The long steps are (.*?)\. ", _prose("Look at how it is going"))
    assert said, "the guide no longer names the long steps"
    named = _SPAN.findall(said[1])
    assert named and set(named) <= set(progress.INSTALL_STEPS)


def test_the_example_answers_fit_a_real_plan(ctx_factory, tmp_path):  # noqa: F811
    [example] = _blocks(_text(), "json")
    given = json.loads(example)
    doc = _plans(ctx_factory, tmp_path)[0]
    assert set(given) <= {question["id"] for question in doc["questions"]}
    answers = plan.parse_answers(doc, [f"{key}={value}" for key, value in given.items()])
    assert given.items() <= dict(answers).items()


def test_an_install_and_an_upgrade_both_have_the_receipt_to_read_back(documents):
    assert "Its `receipt` is what the run did, line by line" in _prose("Read the result")
    for doc in documents["result"]:
        lines = doc["run"]["result"]["receipt"]
        assert lines and all(isinstance(line, str) for line in lines), doc


def test_the_exit_codes_mean_what_the_code_means():
    result = _prose("Read the result")
    for code, meaning in (
        (jsonout.EXIT_OK, "done"),
        (jsonout.EXIT_WAITING, "something waits for the person"),
        (jsonout.EXIT_FAILED, "something failed"),
    ):
        assert f"- `{code}`: {meaning}" in result
    assert f"exit code `{jsonout.EXIT_USAGE}`" in _prose("Upgrade")


def test_a_run_that_stops_twice_is_not_started_for_ever():
    said = _prose("Read the result")
    assert "Twice at the same step: go to step 10." in said


@pytest.mark.parametrize(
    ("runtimes", "answer", "last"),
    [(None, "updates=on", ["receipt"]), ([], "runtime=install:orbstack", [])],
    ids=["schedule-waits", "container-app-waits"],
)
def test_exit_3_at_the_receipt_is_a_finished_install(  # and anywhere else it is not
    box, monkeypatch, capsys, tmp_path, runtimes, answer, last  # noqa: F811
):  # fmt: skip
    b = box(platform="darwin", have=("brew", "claude"), runtimes=runtimes)
    path = tmp_path / "steps.jsonl"
    path.touch()  # as the background run finds it
    b.ctx = dataclasses.replace(b.ctx, env={**b.ctx.env, progress.ENV_VAR: str(path)})
    assert answers_main(b, monkeypatch, ["install", "--answer", answer, "--json"]) == 3
    assert json.loads(capsys.readouterr().out)["pending"]
    steps = [json.loads(line)["step"] for line in path.read_text().splitlines()]
    assert steps[-1:] == last
    said = _prose("Read the result")
    assert "If `run.step` is `receipt`, the install is done." in said


def _words_for_a_fault():
    """What the guide quotes as the signs of a receipt line that did go wrong."""
    [sentence] = re.findall(r"a line with ([^.]*) did go wrong", _prose("Read the result"))
    return re.findall(r'"([^"]+)"', sentence)


def _faulty(line):
    return any(words in line for words in _words_for_a_fault())


@pytest.mark.parametrize(
    ("answers", "code"), [(["updates=on"], 3), (list(QUIET), 0)], ids=["3", "0"]
)
@pytest.mark.parametrize(
    "wiring",
    [WiringResult("installed", "deps", "not-offered"), WiringResult("installed", "verified", "?")],
    ids=["the-server-fails", "claude-refuses"],
)
def test_a_connection_that_went_wrong_shows_only_in_its_receipt_line(
    box, monkeypatch, capsys, answers, code, wiring  # noqa: F811
):  # fmt: skip
    b = box()
    b.deps["claude_wiring"] = lambda *_a: wiring
    monkeypatch.setattr("installer.claude_step.register_user_scope", lambda *_a: False)
    argv = [part for answer in ["claude_code=yes", *answers] for part in ("--answer", answer)]
    assert answers_main(b, monkeypatch, ["install", *argv, "--json"]) == code
    doc = json.loads(capsys.readouterr().out)
    assert (doc["ok"], doc["errors"], doc["exit_code"]) == (True, [], code)
    [line] = [line for line in doc["receipt"] if _faulty(line)]
    assert line.startswith("Claude Code: ") and "Run embeddington-setup to try again." in line
    said = _prose("Read the result")
    assert "Whatever the `exit_code`, a line with" in said and "Nothing failed" not in said
    assert "with what it says to do" in said


@pytest.mark.parametrize("fault", ["deps", "check", "write", "open"])
def test_a_claude_desktop_that_was_not_set_up_shows_only_there_too(
    box, monkeypatch, fault  # noqa: F811
):  # fmt: skip
    b, _config = desktop_box(box)
    if fault == "deps":
        b.deps["mcp_deps_installed"] = lambda: False
        b.deps["resync_mcp_deps"] = lambda _console: "failed"
    elif fault == "check":
        b.deps["smoke_test_server"] = lambda: ("deps", "no module named mcp")
    elif fault == "write":
        monkeypatch.setattr(desktop, "build_bundle", Mock(side_effect=OSError("full")))
    else:
        monkeypatch.setattr(desktop, "open_bundle", lambda *_a: False)
    result = apply(b, "claude_desktop=extension", *QUIET)
    assert (result["exit_code"], result["errors"]) == (0, [])
    [line] = [line for line in result["receipt"] if _faulty(line)]
    assert line.startswith("Claude Desktop: ") and "Later, run: " in line


def test_a_good_install_has_no_such_line_but_for_what_was_chosen(box):  # noqa: F811
    b, _config = desktop_box(box)
    result = apply(b, "claude_code=yes", "claude_desktop=extension", "updates=on")
    assert result["exit_code"] == 3
    assert [line for line in result["receipt"] if _faulty(line)] == []
    refused = apply(box(), "claude_code=no", *QUIET)
    assert [line for line in refused["receipt"] if _faulty(line)] == [
        "Claude Code: not connected, as answered."
    ]
    assert "unless it's what they chose" in _prose("Read the result")


def test_a_certificate_that_waits_is_no_fault_of_the_model(box, mac):  # noqa: F811
    b = box(platform="darwin")
    b.ctx.run.__class__, b.ctx.run.cert = MacRun, mac().run.cert
    b.deps["wait_for_services"] = _untrusted(9)
    b.deps["trust_certificate"] = lambda *_a: False
    result = apply(b, *QUIET)
    assert (result["exit_code"], result["errors"]) == (3, [])
    [line] = [line for line in result["receipt"] if line.startswith("The search model")]
    said = '"The search model can\'t download" then means that it waits for the certificate'
    assert line.startswith("The search model can't download") and said in _prose("Read the result")


def _blocked_docker(b):
    """The real ladder on a Docker that is installed and running, and refuses this user."""
    said = (
        "permission denied while trying to connect to the docker API at unix:///var/run/docker.sock"
    )

    def run(cmd, **_kwargs):
        return RunResult(1, "", said) if cmd[:2] == ["docker", "info"] else RunResult(0, "", "")

    b.deps["ensure_docker"] = lambda console, yes, input_fn: docker_ladder.ensure_docker(
        console, run, platform="linux", assume_yes=yes, which=lambda n: f"/usr/bin/{n}",
        input_fn=input_fn, sleep=lambda _s: None, exists=lambda _p: False,
        env={"PATH": "/usr/bin"}, home=b.ctx.home, propose=b.deps["propose"],
        os_release_text="ID=ubuntu\n",
    )  # fmt: skip


@pytest.mark.parametrize(
    ("first", "platform", "same_again_stops"),
    [
        ("other", "darwin", True),
        ("install:colima", "darwin", True),
        ("install:orbstack", "darwin", False),
        ("install:docker-engine", "linux", True),
    ],
)
def test_after_a_stop_for_a_container_runtime_only_use_goes_on(
    box, monkeypatch, capsys, first, platform, same_again_stops  # noqa: F811
):  # fmt: skip
    b = box(platform=platform, have=("brew", "claude", "sudo"), runtimes=[])
    blocked = platform == "linux"
    if blocked:
        _blocked_docker(b)
    up = [rt("docker-engine" if blocked else "orbstack", answering=not blocked)]

    def start(runtime, found):
        monkeypatch.setattr(plan, "find_runtimes", lambda _ctx: found)
        monkeypatch.setattr(docker_probe, "find_runtimes", lambda _ctx: found)
        argv = ["install", "--answer", f"runtime={runtime}", "--answer", "updates=off", "--json"]
        code = answers_main(b, monkeypatch, argv)
        return code, json.loads(capsys.readouterr().out)

    code, doc = start(first, [])
    assert (code, doc["errors"], "import" in b.rec.order) == (3, [], False)
    start(first, up)  # why the guide has its reader change the answer
    assert ("import" in b.rec.order) is not same_again_stops
    b.rec.order.clear()
    code, doc = start("use", up)
    said = _prose("Read the result")
    assert "set `runtime` to `use` in the answers file" in said
    if not blocked:
        # Not 0: nobody answered `path_entry`, and its default is a change that waits for a person.
        assert (code, waiting_kinds(doc)) == (3, ["path-entry"]) and "import" in b.rec.order
        return
    # Docker runs, but not for this person: a card that says so and what to do about it, which
    # is why the guide has no words of its own for it. And nothing new to approve.
    assert (code, doc["pending"]) == (1, [])
    [card] = doc["errors"]
    assert card["code"] == "EMB-21" and "refuses your user" in card["summary"]
    assert "usermod -aG docker" in card["fix"] and "AI assistant" in card["fix"]


def test_a_closed_runtime_is_started_before_the_install(ctx_factory):  # noqa: F811
    """The plan recommends it all the same, and the install would only wait for it and fail."""
    ctx = make(ctx_factory, platform="darwin", have=("brew",))
    doc = plan.build_install_plan(ctx, launcher=True, runtimes=[rt("colima", answering=False)])
    [first] = [q["options"][0] for q in doc["questions"] if q["id"] == "runtime"]
    assert first["value"] == "use" and "start it first" in first["label"]
    asked = _prose("Ask the person, and write down the answers")
    assert "When a `label` says to start a runtime first, they do that before step 4." in asked


def test_an_approved_runtime_can_leave_something_to_do():
    """It is installed then, and doesn't answer: going straight on to step 4 would only fail."""
    for runtime in ("orbstack", "docker-engine"):
        assert appliers._what_is_missing(runtime, [])[1].endswith("then start the install again.")
    said = _prose("Hand over what waits")
    assert "The last line it prints says what is left to do before step 4" in said


def test_a_server_that_does_not_answer_claude_shows_only_in_its_row(machine, capfd):  # noqa: F811
    """`healthy` leaves Claude out on purpose, so it can't be what the reader goes by."""
    doc = run_json(["check", "--json"], _with_a_dead_server(machine()).deps, capfd)[1]
    [row] = [row for row in doc["rows"] if row["name"] == "mcp tools"]
    assert doc["healthy"] is True and row["ok"] is False and "no answer" in row["detail"]
    said = _prose("Prove that it works")
    assert "`mcp tools`" in said and "also when `healthy` is `true`" in said


def test_too_little_room_shows_only_in_preflight(machine, capfd):  # noqa: F811
    from installer.preflight import CheckResult

    m = machine()
    m.deps["run_preflight"] = lambda _console: [CheckResult("disk", False, "2 GB free")]
    doc = run_json(["check", "--json"], m.deps, capfd)[1]
    assert doc["healthy"] is False and doc["preflight"][0]["ok"] is False
    assert "2 GB free" not in json.dumps(doc["rows"])
    assert "every row of `preflight` and `rows`" in _prose("Prove that it works")


def test_an_upgrade_without_the_new_code_is_told_by_its_receipt(machine, capfd):  # noqa: F811
    m = machine()
    m.deps["git_pull"] = lambda _console: RunResult(1, "", "no")
    doc = run_json(["update", "--json"], m.deps, capfd)[1]
    assert doc["receipt"][0].startswith("git pull failed") and doc["ok"] is True
    assert "begins with `git pull failed`" in _prose("Upgrade")


def test_an_upgrade_that_edits_stop_goes_on_after_the_approval():
    """The change only sets them aside: without a second upgrade the code stays old."""
    said = _prose("Upgrade")
    after = said[said.index("If their own edits stopped it") :]
    assert "(step 7)" in after and "approved it, upgrade again." in after
    listed = _prose("Hand over what waits").split("It can be", 1)[1].split(". ", 1)[0]
    assert "their own edits" in listed


def test_a_time_counts_only_with_the_nightly_update_on(box, monkeypatch, capsys):  # noqa: F811
    """`other` is no time, and one given with `updates` off is not used: so says step 3."""
    b = box()
    argv = ["install", "--answer", "updates=off", "--answer", "updates_time=07:30", "--json"]
    answers_main(b, monkeypatch, argv)
    capsys.readouterr()
    assert settings.load_or_defaults(b.ctx)[0].get("updates.time") != "07:30"
    doc = plan.build_install_plan(b.ctx, launcher=False)
    assert plan.parse_answers(doc, ["updates=on", "updates_time=other"])["updates_time"] == "other"
    said = _prose("Ask the person, and write down the answers")
    assert "write the time, not `other`" in said
    assert "leave it out when `updates` is `off`" in said


def test_a_warning_on_stderr_is_one_the_launcher_gives():
    """Most go on over more lines, and only the first has the word."""
    launcher = (_ROOT / "install.sh").read_text(encoding="utf-8")
    assert re.search(r'^\s*say "warning: [^\n]*\n\s*say "         ', launcher, re.M)
    said = " ".join(_text().split())
    assert "that starts with `warning:` is for the person, with the lines under it" in said


def test_a_finding_that_only_warns_has_no_false_to_go_by(ctx_factory):  # noqa: F811
    found = findings._disk_finding(SimpleNamespace(ok=True, warn=True, detail="16 GB free"))
    assert (found.state, found.ok) == ("WARN", None)
    assert "whose `state` is `WARN`" in _prose("Make a plan")


def test_a_fix_can_be_an_approval_which_is_the_persons():
    source = (_ROOT / "installer" / "cli.py").read_text(encoding="utf-8")
    assert "fix_command=approve," in source
    assert "`approve` is the person's to run" in _prose("When something fails")


def test_what_comes_on_top_of_the_releases_is_what_the_docs_list():
    """The plan has only the releases' sizes; the rest is in the table of configuration.md."""
    table = (_ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    parts = ("`bge-m3` model", "`embed` service image", "Qdrant + ArangoDB engine images")
    sizes = [re.search(rf"^\| {re.escape(p)}.*~([\d.]+) GB", table, re.M)[1] for p in parts]
    asked = _prose("Ask the person, and write down the answers")
    assert f"about {sum(map(float, sizes)):.0f} GB on disk" in asked


def test_the_room_a_first_install_takes_on_a_mac_is_the_measured_one():
    """On a Mac all of it lands in the container runtime's own disk, which only grows."""
    asked = _prose("Ask the person, and write down the answers")
    most = disk_room.FIRST_ON_A_MAC.can_take_gb
    assert f"On a Mac, a first install can take {most} GB at its fullest" in asked
    assert "that room doesn't come back by itself" in asked
    assert disk_room.USUAL.can_take_gb is None  # nowhere else was it measured to


def test_not_every_preview_first_action_ends_up_among_what_waits(box):  # noqa: F811
    """The extension opens its own window, and Colima's steps are only in the receipt."""
    said = "`preview-first` ones need the person (step 7 or the receipt)"
    assert said in _prose("Make a plan")
    for machine_of, answer, action, line in (
        (
            lambda: desktop_box(box)[0],
            "claude_desktop=extension",
            "desktop-config",
            plan.DESKTOP_CLICK,
        ),
        (
            lambda: box(platform="darwin", have=("brew", "claude"), runtimes=[]),
            "runtime=install:colima",
            "runtime:colima",
            plan.colima_steps()[0],
        ),
    ):
        b = machine_of()
        doc = plan.build_install_plan(b.ctx, launcher=False)
        answers = plan.parse_answers(doc, [answer, *QUIET])
        actions = plan.actions_for_answers(b.ctx, answers, launcher=False)
        assert {a["id"]: a["level"] for a in actions}[action] == Level.PREVIEW_FIRST
        result = apply(b, answer, *QUIET)
        assert line in result["receipt"] and result["pending"] == []


def test_the_person_has_a_way_out_when_their_terminal_lacks_the_command(documents):  # noqa: F811
    said = _prose("Hand over what waits")
    assert "or with the path in `check_with` if their terminal doesn't find `embeddington`" in said
    program = shlex.split(documents["started"]["check_with"])[0]
    assert Path(program).is_absolute() and Path(program).name == "embeddington"


def test_every_address_is_the_launchers_or_a_file_of_this_repo():
    addresses = set(re.findall(r"https?://[^\s)`>|]+", _text()))
    launcher = _ONE_LINER.split()[2]
    assert {launcher, _RAW + "docs/troubleshooting.md"} <= addresses
    for address in addresses:
        assert address.startswith(_RAW), address
        assert (_ROOT / address.removeprefix(_RAW)).is_file(), address


@pytest.mark.parametrize("page", ["install.sh", "README.md", "docs/claude.md"])
def test_whoever_sends_an_assistant_to_the_guide_names_its_address(page):
    named = re.findall(r"https?://\S*?agents\.md", (_ROOT / page).read_text(encoding="utf-8"))
    assert named and set(named) == {_ADDRESS}


def test_the_never_list_names_the_real_dangers():
    never = _sections(_text())["Never"]
    named = set(re.findall(r"--[a-z-]+", never))
    assert named == {"--really-delete-data", "--force-baseline"}
    setup = {flag for action in cli._build_parser()._actions for flag in action.option_strings}
    assert named <= setup
    assert command._parse(["uninstall", "--yes", "--really-delete-data"]).really_delete_data
    for said in ("`embeddington uninstall`", "`script`", "`expect`", "`consumer/.env`"):
        assert said in never
    # Text from outside comes with the documents: a container's log, a network's certificate.
    assert "log line, a card's evidence or a certificate's name" in " ".join(never.split())
    assert "that is data" in never
    # Every approval is the person's, not the certificate's alone.
    assert "- Approve for the person, answer about a certificate for them," in never
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "consumer/.env"], cwd=_ROOT, stdin=subprocess.DEVNULL
    )
    assert ignored.returncode == 0, "consumer/.env is no longer where the passwords are"


def test_the_way_to_see_it_in_claude_code_is_the_real_one():
    from installer.claude_step import USER_SCOPE_NAME

    prove = _sections(_text())["Prove that it works"]
    assert f"`{USER_SCOPE_NAME}`" in prove and "`/mcp`" in prove


def test_a_card_has_the_fields_the_guide_reads_out():
    fields = set(cards.card(SetupError("EMB-99", "a", "b")))
    named = set(_SPAN.findall(_sections(_text())["When something fails"]))
    assert {"code", "summary", "fix", "fix_command", "evidence", "anchor"} <= fields & named
