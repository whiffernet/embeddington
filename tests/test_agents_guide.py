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

import pytest

from installer import cli, command
from installer.engine import cards, jsonout, plan, progress
from installer.runner import RunResult
from tests.installer.conftest import FakeRun, _state_dir_in_tmp, pauses  # noqa: F401 - autouse
from tests.installer.engine.conftest import ctx_factory  # noqa: F401 - the fixtures below use it
from tests.installer.engine.test_apply import answers_main, box  # noqa: F401 - a fixture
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
_MOST_LINES = 120
# How the guide may name the command: by name, by its link, and by its full path in the clone.
_PROGRAMS = ("embeddington", "~/.local/bin/embeddington", "FOLDER/.venv/bin/embeddington")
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
    mac = with_index(ctx_factory, platform="darwin", have=("brew", "claude"))
    desktop = tmp_path / "home" / "Library" / "Application Support" / "Claude"
    bare = make(ctx_factory, platform="darwin", have=("brew", "claude"), exists=[desktop])
    linux = make(ctx_factory)
    old = make(ctx_factory, exists=finished(tmp_path))
    return [
        plan.build_install_plan(mac, launcher=True, runtimes=[rt()]),
        plan.build_install_plan(bare, launcher=True, runtimes=[]),
        plan.build_install_plan(linux, launcher=False, runtimes=[]),
        plan.build_install_plan(old, launcher=False, runtimes=[rt()]),
    ]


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
    checked = printed(m, "check")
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
    "Read the result": ("status", "result"),
    "Hand over what waits": ("pending", "result"),
    "Prove that it works": ("check", "plan"),
    "Upgrade": ("status", "result", "plan"),
    "When something fails": ("card", "result", "bundle"),
    "Never": (),
}
# What else the guide may set in `code`, each with a test of its own or nothing to get wrong.
_ELSEWHERE = {
    "consumer/.env", "script", "expect",  # the "Never" test
    "/mcp", "embeddington-local",  # the Claude Code test
    "~/.cache/embeddington", "~/embeddington-answers.json", "ID", "FOLDER",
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
    assert "embeddington approve ID" in _commands(text)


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
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", "consumer/.env"], cwd=_ROOT, stdin=subprocess.DEVNULL
    )
    assert ignored.returncode == 0, "consumer/.env is no longer where the passwords are"


def test_the_way_to_see_it_in_claude_code_is_the_real_one():
    from installer.claude_step import USER_SCOPE_NAME

    prove = _sections(_text())["Prove that it works"]
    assert f"`{USER_SCOPE_NAME}`" in prove and "`/mcp`" in prove


def test_a_card_has_the_fields_the_guide_reads_out():
    from installer.errors import SetupError

    fields = set(cards.card(SetupError("EMB-99", "a", "b")))
    named = set(_SPAN.findall(_sections(_text())["When something fails"]))
    assert {"code", "summary", "fix", "fix_command", "evidence", "anchor"} <= fields & named
