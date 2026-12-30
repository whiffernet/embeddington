"""Pins on the shipped slash commands (.claude/commands/).

These are a product surface: a user types `/emb-ask` and gets whatever this directory
says. Two things can rot silently — a command can name a tool the server does not have
(the MCP tool set has been renamed before), and a command can lose the caveat that was
the whole reason it exists. Both are cheap to pin and expensive to notice in the field.
"""

import json
import re
import shlex
import subprocess
from pathlib import Path

import pytest

from installer import cli, command
from installer.runner import RunResult
from tests.installer.conftest import _state_dir_in_tmp, pauses  # noqa: F401 - autouse
from tests.installer.engine.conftest import ctx_factory  # noqa: F401 - machine uses it
from tests.installer.engine.test_json_purity import (  # noqa: F401 - fixtures
    _nothing_of_this_clone_is_masked_with,
    machine,
    run_json,
)
from tests.test_install_sh import _BASH, _logged, _rig, _second_start_rig, _world

_ROOT = Path(__file__).resolve().parents[1]
_COMMANDS = _ROOT / ".claude" / "commands"
_SERVER = _ROOT / "mcp" / "server.py"

EXPECTED = {
    "embeddington-ask",
    "embeddington-search",
    "embeddington-find",
    "embeddington-entity",
    "embeddington-neighbors",
    "embeddington-path",
    "embeddington-schema",
    "embeddington-doctor",
    "embeddington-update",
    "embeddington-install",
}

# The commands that run something on the computer, and what each may run without a question.
# Only what reads, or what the user asked for by typing the command: starting an install and
# everything that approves or deletes stays a question.
MAINTENANCE = {
    "embeddington-doctor": [".venv/bin/embeddington-setup --check"],
    "embeddington-update": [
        ".venv/bin/embeddington status --json",
        ".venv/bin/embeddington update --background --json",
        ".venv/bin/embeddington pending --json",
    ],
    "embeddington-install": [
        'EMBEDDINGTON_INSTALL_DIR="$PWD" bash install.sh --plan --json',
        ".venv/bin/embeddington status --json",
        ".venv/bin/embeddington pending --json",
        ".venv/bin/embeddington check --json",
    ],
}

# Both names the server can be registered under: the project-scoped .mcp.json uses
# "embeddington", the wizard's user-scope registration uses "embeddington-local".
_SERVERS = ("embeddington", "embeddington-local")

# Anything shaped like one of this server's tool names, wherever it appears in a command.
_TOOL_SHAPED = re.compile(r"\b(enrich|vector_search|kg_[a-z_]+)\b")


def _command_files():
    return sorted(_COMMANDS.glob("*.md"))


def _frontmatter(path):
    """The YAML block between the leading --- fences, as a dict of raw strings."""
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n"), f"{path.name} has no frontmatter"
    block = text.split("---\n", 2)[1]
    out = {}
    for line in block.splitlines():
        if ":" in line:
            key, value = line.split(":", 1)
            out[key.strip()] = value.strip().strip('"')
    return out


def _server_tools():
    """Every function decorated with @mcp.tool in the server."""
    lines = _SERVER.read_text(encoding="utf-8").splitlines()
    tools = set()
    for i, line in enumerate(lines):
        if line.strip() == "@mcp.tool":
            for follow in lines[i + 1 : i + 4]:
                match = re.match(r"async def (\w+)\(", follow)
                if match:
                    tools.add(match.group(1))
                    break
    return tools


def test_the_expected_command_set_is_present():
    assert {p.stem for p in _command_files()} == EXPECTED


@pytest.mark.parametrize("path", _command_files(), ids=lambda p: p.stem)
def test_every_command_has_a_description(path):
    """The description is what the user reads in /help — an unnamed command is unusable."""
    assert _frontmatter(path).get("description")


@pytest.mark.parametrize("path", _command_files(), ids=lambda p: p.stem)
def test_commands_only_reference_tools_the_server_actually_exposes(path):
    """A command naming a tool that does not exist fails at the worst possible moment:
    in front of a user, as a confusing model error rather than a clear one."""
    referenced = set(_TOOL_SHAPED.findall(path.read_text(encoding="utf-8")))
    unknown = referenced - _server_tools()
    assert not unknown, f"{path.name} references non-existent tool(s): {sorted(unknown)}"


def _body(path):
    """A command without its frontmatter: what Claude is told to do."""
    return path.read_text(encoding="utf-8").split("---\n", 2)[2]


@pytest.mark.parametrize("stem", MAINTENANCE)
def test_commands_that_shell_out_pre_approve_only_their_own_commands(stem):
    """allowed-tools PRE-APPROVES rather than restricts, so a broad `Bash` grant here would
    hand a whole turn blanket shell approval. Each maintenance command names, whole and
    without a wildcard, commands its body tells Claude to run."""
    path = _COMMANDS / f"{stem}.md"
    allowed = _frontmatter(path)["allowed-tools"]
    assert allowed == ", ".join(f"Bash({line})" for line in MAINTENANCE[stem])
    assert not re.search(r"\*|approve|reject|uninstall|--answers|--yes|--really|--force", allowed)
    body = _body(path)
    for line in MAINTENANCE[stem]:
        assert line in body, f"{path.name} pre-approves what it never asks for: {line}"


@pytest.mark.parametrize("stem", ["embeddington-update", "embeddington-install"])
def test_the_embeddington_commands_they_run_exist(stem):
    lines = re.findall(r"\.venv/bin/embeddington ([^`\n]+)", _body(_COMMANDS / f"{stem}.md"))
    assert lines
    for line in lines:
        command._parse(shlex.split(line))  # a usage error would end the test here


def test_update_quotes_the_receipt_as_the_code_prints_it():
    """It tells Claude what each line means, so the lines have to be the real ones."""
    body = _prose(_COMMANDS / "embeddington-update.md")
    assert "`run.result.receipt`" in body
    quoted = re.findall(r"\*\*\"(.+?)\"\*\*", body)
    did = {"data_mode": "diffs", "applied": 0, "deps": False, "env": []}
    news = cli._update_receipt(did, 1, 1, True, None, "/clone")
    quiet = cli._update_receipt(did, 1, 1, False, None, "/clone")
    assert [line in news for line in quoted] == [True, True, False]
    assert [line in quiet for line in quoted] == [False, False, True]
    assert '"already current"' in body and "Data:     already current" in quiet
    assert cli._OUTCOME_WORDS["up-to-date"] == "already current"  # a release's line says so
    failed = cli._update_receipt(did, 1, 1, False, None, "/clone", smoke=("timeout", ""))
    assert "see EMB-52 above" in body and "see EMB-52 above" in failed


def test_update_tells_when_the_new_code_could_not_be_fetched(machine, capfd):  # noqa: F811
    m = machine()
    m.deps["git_pull"] = lambda _console: RunResult(1, "", "no")
    first = run_json(["update", "--json"], m.deps, capfd)[1]["receipt"][0]
    body = _prose(_COMMANDS / "embeddington-update.md")
    assert (
        first.startswith("git pull failed") and "**A line begins with `git pull failed`**" in body
    )


def test_update_tells_which_packages_could_not_be_refreshed(machine, capfd):  # noqa: F811
    m = machine()
    m.deps["git_changed_files"] = lambda _pre: ["pyproject.toml", "mcp/requirements.txt"]
    m.deps["mcp_deps_installed"] = lambda: True
    m.deps["resync_venv"] = lambda _console: RunResult(1, "", "no")
    m.deps["resync_mcp_deps"] = lambda _console: "failed"
    receipt = run_json(["update", "--json"], m.deps, capfd)[1]["receipt"]
    body = _prose(_COMMANDS / "embeddington-update.md")
    quoted = re.search(r"\*\*Packages couldn't be refreshed\*\* \(\"(.+?)\", \"(.+?)\"\)", body)
    assert [line.startswith(said) for line, said in zip(receipt, quoted.groups())] == [True, True]


def test_update_hands_over_the_command_the_program_gives():
    """The short name isn't found on every computer, so neither command writes it itself."""
    for stem in ("embeddington-update", "embeddington-install"):
        body = _prose(_COMMANDS / f"{stem}.md")
        assert "`approve_with`" in body and "embeddington approve" not in body


def test_update_knows_that_the_run_that_is_going_may_not_be_its_own():
    assert "`already_running`" in _prose(_COMMANDS / "embeddington-update.md")


def _install_lines():
    """The launcher commands in /embeddington-install: the plan, then the start."""
    text = _body(_COMMANDS / "embeddington-install.md")
    lines = [
        line.strip()
        for block in re.findall(r"```bash\n(.*?)```", text, re.S)
        for line in block.splitlines()
        if "install.sh" in line
    ]
    assert len(lines) == 2, lines
    return lines


def _in_the_clone(rig, clone, line):
    """Run one of its commands as Claude would: in the clone, with no terminal."""
    (clone / "install.sh").write_bytes((_ROOT / "install.sh").read_bytes())
    (rig.bin / "bash").symlink_to(_BASH)
    return subprocess.run(
        [_BASH, "-c", line],
        capture_output=True,
        text=True,
        env=rig.env,
        cwd=clone,
        start_new_session=True,
        timeout=120,
    )


def test_install_plans_for_the_clone_it_was_typed_in(tmp_path):
    rig = _world(_rig(tmp_path))
    clone = rig.home / "code" / "my embeddington"
    (clone / ".git").mkdir(parents=True)
    proc = _in_the_clone(rig, clone, _install_lines()[0])
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["kind"] == "install-plan"
    [asked] = [line for line in _logged(rig, "venv-python") if "installer.engine" in line]
    assert f"--install-dir {clone} |" in asked


def test_install_starts_in_the_clone_it_was_typed_in(tmp_path):
    rig = _second_start_rig(tmp_path)
    clone = rig.home / "code" / "my embeddington"
    clone.parent.mkdir()
    rig.clone.rename(clone)
    (rig.home / "embeddington-answers.json").write_text('{"updates": "off"}')
    proc = _in_the_clone(rig, clone, _install_lines()[1])
    assert proc.returncode == 0, proc.stderr
    assert _logged(rig, "embeddington") == [
        f"install --answers {rig.home}/embeddington-answers.json --background --json"
    ]
    assert not (rig.home / "embeddington").exists()


def test_install_leaves_the_rest_to_the_guide():
    """One set of instructions: the guide's. This command only says what a clone changes."""
    body = _prose(_COMMANDS / "embeddington-install.md")
    assert "`docs/agents.md`" in body
    guide = (_ROOT / "docs" / "agents.md").read_text(encoding="utf-8")
    steps = dict(re.findall(r"^## (\d+)\. (.+)$", guide, re.M))
    assert (steps["2"], steps["4"]) == ("Make a plan", "Start it")
    assert "step 2" in body.lower() and "step 4" in body.lower()
    assert '"When something fails" and "Never"' in body  # not only the steps of an install
    assert {steps["10"], "Never"} <= set(re.findall(r"^## (?:\d+\. )?(.+)$", guide, re.M))
    assert "approve" in body


@pytest.mark.parametrize(
    "path",
    [p for p in _command_files() if p.stem not in MAINTENANCE],
    ids=lambda p: p.stem,
)
def test_query_commands_pre_approve_both_server_names(path):
    """The server answers to two names depending on how it was registered. Pre-approving
    only one leaves a permission prompt in front of half the users."""
    grant = _frontmatter(path).get("allowed-tools", "")
    referenced = set(_TOOL_SHAPED.findall(path.read_text(encoding="utf-8")))
    for tool in referenced:
        for server in _SERVERS:
            assert f"mcp__{server}__{tool}" in grant, f"{path.name} omits {server}/{tool}"


def test_no_query_command_grants_bash():
    """Nothing in the query path shells out; a stray Bash grant would be an unnoticed
    escalation on a command a user runs casually."""
    for path in _command_files():
        if path.stem in MAINTENANCE:
            continue
        assert "Bash" not in _frontmatter(path).get("allowed-tools", "")


def test_neighbors_warns_about_depth_and_predicate_guessing():
    """Two documented traps: depth 2 from a hub produces unreadable volume, and a guessed
    predicate returns nothing while looking exactly like an empty neighbourhood."""
    body = _prose(_COMMANDS / "embeddington-neighbors.md")
    assert "kg_schema" in body
    assert "depth" in body.lower() and "truncation" in body


def test_find_explains_what_the_id_is_for():
    """The id is the whole point: every other KG command needs one and cannot take a name."""
    body = _prose(_COMMANDS / "embeddington-find.md")
    assert "degree" in body
    assert "document ID" in body or "document id" in body.lower()


def _prose(path):
    """File text with wrapping collapsed — these are prose files, so a phrase that must be
    present will not sit conveniently on one line."""
    return " ".join(path.read_text(encoding="utf-8").split())


def test_ask_carries_the_do_not_fabricate_contract():
    """enrich's own docstring instructs callers to say what was NOT found on a weak or
    absent grounding tier. A command that drops that instruction quietly re-enables the
    confident-fabrication failure the grounding signal was built to catch."""
    body = _prose(_COMMANDS / "embeddington-ask.md")
    assert "grounding.tier" in body
    assert '"weak"' in body and '"none"' in body
    assert "not in the returned content" in body


def test_path_carries_the_hub_caveat():
    """Measured on this graph: most paths between arbitrary entities route through a few
    hubs, and for most such pairs no hub-free route exists at all. A path command without
    that caveat invites narrating a relationship that isn't there."""
    body = _prose(_COMMANDS / "embeddington-path.md")
    assert "hub" in body.lower()
    assert "no_path" in body


def test_worktrees_are_ignored_so_committing_commands_is_safe():
    """.claude/ is now a tracked directory; a working clone also grows .claude/worktrees/."""
    assert ".claude/worktrees/" in (_ROOT / ".gitignore").read_text(encoding="utf-8")


_COMMAND_REF = re.compile(r"`/([a-z][a-z0-9-]*)`")


@pytest.mark.parametrize("path", _command_files(), ids=lambda p: p.stem)
def test_commands_only_point_at_commands_that_exist(path):
    """A command telling the user to run another one is a promise the repo has to keep.

    Renaming the set from /emb-* to /embeddington-* updated the FILENAMES and left two
    bodies pointing at commands that no longer existed — the tool-reference pin could not
    see it, because a command name is not a tool name.
    """
    referenced = {m for m in _COMMAND_REF.findall(path.read_text(encoding="utf-8")) if "emb" in m}
    unknown = referenced - EXPECTED
    assert not unknown, f"{path.name} points at non-existent command(s): {sorted(unknown)}"


@pytest.mark.parametrize("page", ["README.md", "docs/claude.md"])
def test_the_docs_only_name_commands_that_exist(page):
    """The README names /embeddington-ask; the slash-command table lives in docs/claude.md
    since the README became a landing page (#175)."""
    text = (_ROOT / page).read_text(encoding="utf-8")
    referenced = {m for m in _COMMAND_REF.findall(text) if "emb" in m}
    assert referenced, f"{page} names no slash command; the check found nothing to check"
    unknown = referenced - EXPECTED
    assert not unknown, f"{page} points at non-existent command(s): {sorted(unknown)}"
