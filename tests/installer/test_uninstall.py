"""Uninstall: consent gates, gate ORDER, --yes semantics, rc-checked removals.

Interactive prompt order (all items present): cron -> containers -> embed_models ->
[foreign acknowledgment] -> data volumes (typed) -> state dir -> clone (typed).
Every answer list below is written against that exact order — a new prompt anywhere
shifts the sequences, and the with-cron test exists to catch exactly that.

Gate-presence pins use console OUTPUT (the typed-gate prompt text must not appear when
acknowledgment was declined): asserting only on surviving volumes is vacuous, because
a later "n" also keeps them.
"""

import io
import json
import os
import shlex
import subprocess
import tempfile
from pathlib import Path

import pytest
from rich.console import Console

from installer import launchd, runner, uninstall
from installer.cron import cron_line
from installer.errors import SetupError
from installer.runner import RunResult
from tests.installer.conftest import FakeHttp, Hangs, without_windows, write_agent
from tests.installer.uninstall_box import Box

KNOWN_QDRANT = (200, '{"result": {"collections": [{"name": "technology"}]}}')
FOREIGN_QDRANT = (
    200,
    '{"result": {"collections": [{"name": "technology"}, {"name": "my_precious_data"}]}}',
)
TYPED_GATE_TEXT = "cannot be undone"
ACK_TEXT = "Acknowledge"


class MapRun:
    """Run fake keyed on command-prefix; unmatched commands succeed with rc 0.

    The default world has NO user-scope MCP registration: `claude mcp get` fails, so the
    manifest carries no registration item and these tests answer only the prompts they
    were written for. A test that wants one maps that prefix to rc 0. The usual volumes are there.
    """

    USUAL = {
        "claude mcp get": RunResult(1, "", "no server found"),
        "docker volume ls": RunResult(
            0, "consumer_qdrant_storage\nconsumer_arango_data\nconsumer_embed_models\n", ""
        ),
        "docker compose ps": RunResult(0, "qdrant\narango\nembed\n", ""),
    }

    def __init__(self, mapping=None):
        self.calls = []
        self.mapping = dict(self.USUAL, **dict(mapping or {}))

    def __call__(self, cmd, *, cwd=None, stream=False, **_how):
        self.calls.append({"cmd": list(cmd), "cwd": cwd, "stream": stream})
        for prefix, res in self.mapping.items():
            if " ".join(cmd).startswith(prefix):
                return res
        return RunResult(0, "", "")


def make_repo(tmp_path):
    (tmp_path / "consumer").mkdir(exist_ok=True)
    (tmp_path / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=pw\n")
    (tmp_path / "state").mkdir(exist_ok=True)  # a test may have seeded it
    (tmp_path / "state" / ".cursor").write_text("abc\n")
    return tmp_path


def drive(
    tmp_path,
    answers,
    *,
    qdrant=KNOWN_QDRANT,
    dbs=("technology_kg", "_system"),
    assume_yes=False,
    really=False,
    crontab="",
    run=None,
    http_get=None,
    list_databases=None,
    platform="linux",
):
    """Run run_uninstall fully faked; returns (rc, recorder, console_output)."""
    repo = make_repo(tmp_path)
    recorder = {"rmtree": [], "execv": []}
    console = Console(file=io.StringIO(), force_terminal=False, width=200)
    it = iter(answers)
    rc = uninstall.run_uninstall(
        console,
        run if run is not None else MapRun(),
        repo,
        assume_yes=assume_yes,
        really_delete_data=really,
        env={"EMBEDDINGTON_HOME": str(repo / "state")},
        home=repo,
        http_get=http_get if http_get is not None else FakeHttp({":6333/collections": qdrant}),
        list_databases=list_databases or (lambda: list(dbs)),
        crontab_text=crontab,
        platform=platform,
        input_fn=lambda: next(it),
        rmtree=lambda p: recorder["rmtree"].append(str(p)),
        execv=lambda *a: recorder["execv"].append(a),
        mkstemp=lambda suffix="", prefix="": tempfile.mkstemp(
            suffix=suffix, prefix=prefix, dir=tmp_path
        ),
    )
    return rc, recorder, console.file.getvalue()


def joined(run):
    return [" ".join(c["cmd"]) for c in run.calls]


# --- interactive gates ---------------------------------------------------------------


def test_all_declined_removes_nothing(tmp_path):
    run = MapRun()
    rc, rec, _ = drive(tmp_path, ["n", "n", "n", "n", "n"], run=run)
    assert rc == 0
    assert rec["rmtree"] == [] and rec["execv"] == []
    assert not any("compose down" in c or "volume rm" in c for c in joined(run))


def test_typed_delete_removes_data_volumes_with_exact_names(tmp_path):
    run = MapRun()
    drive(tmp_path, ["n", "n", "delete", "n", "n"], run=run)
    assert any(
        c["cmd"] == ["docker", "volume", "rm", "consumer_qdrant_storage", "consumer_arango_data"]
        for c in run.calls
    )


def test_y_at_the_typed_gate_keeps_data(tmp_path):
    run = MapRun()
    drive(tmp_path, ["n", "n", "y", "n", "n"], run=run)
    assert not any("volume rm" in c and "qdrant_storage" in c for c in joined(run))


def test_interactive_clone_requires_typed_delete_not_y(tmp_path):
    run = MapRun()
    _, rec, _ = drive(tmp_path, ["n", "n", "n", "n", "y"], run=run)
    assert rec["execv"] == []  # "y" is not "delete"


def test_state_dir_prompt_warns_about_the_guard_when_data_kept(tmp_path):
    _, rec, out = drive(tmp_path, ["n", "n", "n", "y", "n"])
    assert rec["rmtree"]  # state dir removed on consent
    assert "EMB-43" in out  # ...but only after the keeping-the-graph warning


# --- the foreign-data acknowledgment gate --------------------------------------------


def test_declined_acknowledgment_never_even_offers_the_typed_gate(tmp_path):
    # [CRITIC] Pinned via OUTPUT: if the ack gate were deleted, the typed-gate prompt
    # would appear (and consume "delete"); asserting only on kept volumes is vacuous.
    run = MapRun()
    _, _, out = drive(tmp_path, ["n", "n", "n", "delete", "n"], qdrant=FOREIGN_QDRANT, run=run)
    assert "my_precious_data" in out
    assert TYPED_GATE_TEXT not in out
    assert not any("volume rm" in c and "qdrant_storage" in c for c in joined(run))


def test_acknowledgment_precedes_the_typed_gate_and_then_deletes(tmp_path):
    run = MapRun()
    _, _, out = drive(tmp_path, ["n", "n", "y", "delete", "n", "n"], qdrant=FOREIGN_QDRANT, run=run)
    assert out.index(ACK_TEXT) < out.index(TYPED_GATE_TEXT)  # gate ORDER is load-bearing
    assert any("volume rm" in c and "qdrant_storage" in c for c in joined(run))


def test_foreign_arango_database_is_named(tmp_path):
    foreign = uninstall.inspect_stores(
        FakeHttp({":6333/collections": KNOWN_QDRANT}),
        lambda: ["technology_kg", "_system", "secret_side_project"],
    ).foreign
    assert foreign == ["arango db: secret_side_project"]


def test_a_v3_schema_technology_kg_is_not_foreign(tmp_path):
    """Arango foreign-data detection is DATABASE-scoped (KNOWN_ARANGO_DBS), not
    collection-scoped -- it never enumerates entities_v2 vs entities_v3 inside
    technology_kg, so a v3-cutover install (Task 5) must not need, and does not
    get, a code change here to keep passing this check."""
    foreign = uninstall.inspect_stores(
        FakeHttp({":6333/collections": KNOWN_QDRANT}),
        lambda: ["technology_kg", "_system"],
    ).foreign
    assert foreign == []


def test_uninspectable_stores_show_emb61_but_still_gate(tmp_path):
    run = MapRun()
    _, _, out = drive(tmp_path, ["n", "n", "delete", "n", "n"], qdrant=(500, ""), run=run)
    assert "EMB-61" in out  # the warning has its registered code, not a bare sentence
    assert any("volume rm" in c and "qdrant_storage" in c for c in joined(run))


# --- unattended (--yes) semantics ----------------------------------------------------


def explode():
    raise AssertionError("a --yes run must never read input")


def test_unattended_with_foreign_data_never_prompts_and_keeps_volumes(tmp_path):
    run = MapRun()
    rc, rec, out = drive(tmp_path, [], qdrant=FOREIGN_QDRANT, assume_yes=True, really=True, run=run)
    assert rc == 0
    assert not any("volume rm" in c and "qdrant_storage" in c for c in joined(run))
    assert "my_precious_data" in out and "KEPT" in out


def test_yes_without_really_delete_data_keeps_data_and_clone(tmp_path):
    run = MapRun()
    rc, rec, _ = drive(tmp_path, [], assume_yes=True, really=False, run=run)
    assert rc == 0
    assert any("compose down" in c for c in joined(run))  # safe items still removed
    assert not any("volume rm" in c and "qdrant_storage" in c for c in joined(run))
    assert rec["execv"] == []


def test_yes_with_really_removes_everything_when_clean(tmp_path):
    run = MapRun()
    rc, rec, _ = drive(tmp_path, [], assume_yes=True, really=True, run=run)
    cmds = joined(run)
    assert any("compose down" in c for c in cmds)
    assert any("volume rm" in c and "arango_data" in c for c in cmds)
    # Order pin: containers stop BEFORE their volumes are removed.
    down_idx = next(i for i, c in enumerate(cmds) if "compose down" in c)
    rm_idx = next(i for i, c in enumerate(cmds) if "volume rm" in c and "arango_data" in c)
    assert down_idx < rm_idx
    assert rec["rmtree"] and rec["execv"]


def test_unattended_dirty_clone_is_kept(tmp_path):
    run = MapRun({"git status": RunResult(0, " M consumer/.env\n?? my_notes.md\n", "")})
    rc, rec, out = drive(tmp_path, [], assume_yes=True, really=True, run=run)
    assert rec["execv"] == []  # untracked files are user data — no unattended deletion
    assert "my_notes.md" in out


def test_no_shared_runtime_removal_commands_ever(tmp_path):
    run = MapRun()
    drive(tmp_path, [], assume_yes=True, really=True, run=run)
    for c in joined(run):
        assert not c.startswith(
            ("brew uninstall", "brew remove", "apt-get remove", "dnf remove", "apt remove")
        )


# --- rc-checking, names, cron, dirty listing ------------------------------------------


def test_volume_rm_failure_lands_in_failed_not_removed(tmp_path):
    run = MapRun({"docker volume rm": RunResult(1, "", "volume is in use")})
    _, _, out = drive(tmp_path, ["n", "n", "delete", "n", "n"], run=run)
    assert "FAILED" in out
    removed_line = next(line for line in out.splitlines() if "Removed:" in line)
    assert "data_volumes" not in removed_line


def test_resolved_volume_names_respect_a_custom_project_prefix(tmp_path):
    run = MapRun(
        {
            "docker volume ls": RunResult(
                0, "myproj_qdrant_storage\nmyproj_arango_data\nmyproj_embed_models\n", ""
            )
        }
    )
    drive(tmp_path, ["n", "n", "delete", "n", "n"], run=run)
    assert any("volume rm" in c and "myproj_qdrant_storage" in c for c in joined(run))


def test_resolved_volume_names_are_shown_at_the_gate_before_deletion(tmp_path):
    # [CRITIC] resolve_volume_names suffix-matches and can over-match a second compose
    # project's stopped volume; the typed-delete prompt and the receipt must both name
    # the resolved list so an over-match is visible before AND after deletion, not just
    # discoverable by re-running `docker volume ls`.
    run = MapRun(
        {
            "docker volume ls": RunResult(
                0, "myproj_qdrant_storage\nmyproj_arango_data\nmyproj_embed_models\n", ""
            )
        }
    )
    _, _, out = drive(tmp_path, ["n", "n", "delete", "n", "n"], run=run)
    pre_delete_out = out[: out.index(TYPED_GATE_TEXT)]
    assert "myproj_qdrant_storage" in pre_delete_out
    assert "myproj_arango_data" in pre_delete_out
    removed_line = next(line for line in out.splitlines() if "Removed:" in line)
    assert "myproj_qdrant_storage" in removed_line
    assert "myproj_arango_data" in removed_line


def test_with_cron_line_the_cron_prompt_comes_first(tmp_path):
    # Pins prompt POSITION: the cron offer must consume the first answer, or every
    # later gate shifts by one on real boxes that carry the cron line.
    cron = "0 6 * * * cd $HOME/embeddington && .venv/bin/embeddington-consume update\n"
    run = MapRun()
    drive(tmp_path, ["y", "n", "n", "n", "n", "n"], crontab=cron, run=run)
    assert any(c["cmd"][0] == "crontab" and len(c["cmd"]) == 2 for c in run.calls)
    assert not any("compose down" in c for c in joined(run))  # its answer was the 2nd "n"


def test_with_new_form_cron_line_the_cron_prompt_is_still_offered(tmp_path):
    # Dual-marker gap (critique): the manifest gate used to check only the legacy
    # substring, so a crontab holding ONLY the new self-upgrading line was never even
    # offered for removal. Mirrors test_with_cron_line_the_cron_prompt_comes_first but
    # with the new-form line as the ONLY embeddington line present.
    cron = cron_line(str(tmp_path / "embeddington")) + "\n"
    run = MapRun()
    drive(tmp_path, ["y", "n", "n", "n", "n", "n"], crontab=cron, run=run)
    assert any(c["cmd"][0] == "crontab" and len(c["cmd"]) == 2 for c in run.calls)
    assert not any("compose down" in c for c in joined(run))  # its answer was the 2nd "n"


def test_crontab_line_is_removed_surgically():
    cron = (
        "MAILTO=e\n"
        "0 6 * * * cd $HOME/embeddington && .venv/bin/embeddington-consume update\n"
        "0 7 * * * /usr/bin/backup.sh\n"
    )
    kept = uninstall.strip_cron_lines(cron)
    assert "embeddington-consume" not in kept
    assert "backup.sh" in kept and "MAILTO=e" in kept


def test_dirty_files_returns_first_twenty_and_the_total(tmp_path):
    lines = "\n".join(f"?? file_{i}.txt" for i in range(25)) + "\n"
    run = MapRun({"git status": RunResult(0, lines, "")})
    names, total = uninstall.dirty_files(run, tmp_path)
    assert len(names) == 20 and total == 25
    assert "file_0.txt" in names


class GitRun(MapRun):
    """`MapRun` that hands every git command to the real git."""

    def __call__(self, cmd, **how):
        if cmd[0] != "git":
            return super().__call__(cmd, **how)
        self.calls.append({"cmd": list(cmd), "cwd": how.get("cwd"), "stream": False})
        return runner.run(cmd, **how)


@pytest.fixture
def clean_clone(tmp_path, monkeypatch):
    """A clone with nothing to commit, and a way to run git in it."""
    for key, value in {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        **{f"GIT_{who}_NAME": "t" for who in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{who}_EMAIL": "t@example.org" for who in ("AUTHOR", "COMMITTER")},
    }.items():
        monkeypatch.setenv(key, value)

    def git(*args):
        done = runner.run(["git", *args], cwd=tmp_path)
        assert done.rc == 0, done.err
        return done.out

    make_repo(tmp_path)
    git("init", "-q", "-b", "main")
    git("add", "-A")
    git("commit", "-q", "-m", "all of it")
    return git


def set_aside(git, tmp_path, message="my own work"):
    """Put an edit of a tracked file into the clone's stash."""
    (tmp_path / "consumer" / ".env").write_text(f"EDITED={message}\n")
    git("stash", "push", "-q", "-m", message)
    assert git("status", "--porcelain") == ""


def test_an_unattended_uninstall_deletes_a_clone_that_holds_nothing(tmp_path, clean_clone):
    _, rec, out = drive(tmp_path, [], assume_yes=True, really=True, run=GitRun())
    assert rec["execv"] and "Clone KEPT" not in out


def test_an_unattended_uninstall_keeps_a_clone_with_edits_in_the_stash(tmp_path, clean_clone):
    set_aside(clean_clone, tmp_path)
    _, rec, out = drive(tmp_path, [], assume_yes=True, really=True, run=GitRun())
    assert rec["execv"] == [] and "Clone KEPT" in out
    assert "set aside in git's stash: stash@{0}: On main: my own work" in out


def test_the_question_about_the_clone_names_the_edits_in_the_stash(tmp_path, clean_clone):
    set_aside(clean_clone, tmp_path)
    _, rec, out = drive(tmp_path, ["n", "n", "n", "n", "delete"], run=GitRun())
    entry = "set aside in git's stash: stash@{0}: On main: my own work"
    question = "(including .venv and what is listed above)? This is irreversible."
    assert out.index(entry) < out.index(question)
    assert rec["execv"]  # it was named, and the person said yes


@pytest.mark.parametrize("answers", [[], ["n", "n", "n", "n", "n"]], ids=["unattended", "asked"])
def test_a_stash_that_cannot_be_read_counts_as_one_that_holds_something(tmp_path, answers):
    run = MapRun({"git stash": RunResult(128, "", "fatal: bad object refs/stash")})
    _, rec, out = drive(tmp_path, answers, assume_yes=not answers, really=not answers, run=run)
    assert rec["execv"] == []
    assert "whatever is in git's stash, which couldn't be read" in out
    assert ("Clone KEPT" in out) is (not answers)


@pytest.mark.parametrize("answers", [[], ["n", "n", "n", "n", "n"]], ids=["unattended", "asked"])
def test_a_clone_that_git_cannot_look_through_counts_as_an_edited_one(tmp_path, answers):
    run = MapRun({"git status": RunResult(128, "", "fatal: index file corrupt")})
    _, rec, out = drive(tmp_path, answers, assume_yes=not answers, really=not answers, run=run)
    assert rec["execv"] == []
    assert "any files you edited or added, which git couldn't list" in out
    assert ("Clone KEPT" in out) is (not answers)


def test_a_stash_entry_is_untrusted_text(tmp_path):
    line = "stash@{0}: On main: [red]x[/red] :art: \x1b[2J" + "y" * 500
    run = MapRun({"git stash": RunResult(0, line + "\n", "")})
    _, _, out = drive(tmp_path, [], assume_yes=True, really=True, run=run)
    (shown,) = [row for row in out.splitlines() if "stash@{0}" in row]
    assert "On main: [red]x[/red] :art: [2Jyyy" in shown
    assert shown.endswith("y…") and len(shown) < 200


def test_the_stash_is_named_beside_more_files_than_are_listed(tmp_path):
    files = "".join(f"?? file_{i}.txt\n" for i in range(25))
    run = MapRun(
        {
            "git status": RunResult(0, files, ""),
            "git stash": RunResult(0, "stash@{0}: WIP on main: 1 a\n", ""),
        }
    )
    names, total = uninstall.dirty_files(run, tmp_path)
    assert len(names) == 20 and total == 26
    assert names[0] == "set aside in git's stash: stash@{0}: WIP on main: 1 a"


def test_receipt_includes_the_clone_fate(tmp_path):
    _, _, out = drive(tmp_path, ["n", "n", "n", "n", "n"])
    removed_or_kept = out[out.index("Removed:") :]
    assert "clone" in removed_or_kept  # printed AFTER the clone decision


# --- the MCP registration is ours to clean up (issue #85) -------------------


def test_registration_appears_in_the_manifest_when_present(tmp_path):
    from installer import claude_step
    from installer.runner import RunResult
    from tests.installer.conftest import FakeRun

    present = FakeRun()  # every probe rc 0 -> registration exists
    keys = [
        i.key for i in uninstall.build_manifest(tmp_path, present, home=tmp_path, crontab_text="")
    ]
    assert "mcp-registration" in keys

    absent = FakeRun([RunResult(1, "", "no server found")])
    keys = [
        i.key for i in uninstall.build_manifest(tmp_path, absent, home=tmp_path, crontab_text="")
    ]
    assert "mcp-registration" not in keys
    assert claude_step.USER_SCOPE_NAME  # named, not hardcoded at the call site


def test_uninstall_offers_and_removes_the_registration_when_present(tmp_path):
    """Ours to clean up: the wizard created it, so leaving it behind would point Claude
    at a clone that may be gone."""
    run = MapRun({"claude mcp get": RunResult(0, "", "")})
    rc, _, out = drive(tmp_path, [], assume_yes=True, really=False, run=run)
    assert rc == 0
    removed = [c for c in run.calls if c["cmd"][:3] == ["claude", "mcp", "remove"]]
    assert removed, "the registration must actually be removed, not just listed"
    assert "embeddington-local" in out


# --- the stores must be inspected while they can still answer --------------


class StackAwareRun(MapRun):
    """MapRun that remembers when the containers were taken down."""

    def __init__(self, mapping=None):
        super().__init__(mapping)
        self.stack_down = False

    def __call__(self, cmd, **kwargs):
        if cmd[:3] == ["docker", "compose", "down"]:
            self.stack_down = True
        return super().__call__(cmd, **kwargs)


class StackAwareHttp:
    """An HTTP fake that goes dark once the containers are removed.

    The existing FakeHttp answers whatever the run state is, which is exactly why the old
    ordering looked fine under test: inspection ran after `docker compose down`, and only
    a fake that models a stopped stack can tell the difference.
    """

    def __init__(self, run, responses):
        self.run = run
        self.responses = dict(responses)

    def __call__(self, url, timeout=5):
        if self.run.stack_down:
            raise ConnectionRefusedError(f"connection refused (containers are gone): {url}")
        for fragment, reply in self.responses.items():
            if fragment in url:
                return reply
        raise ConnectionRefusedError(f"connection refused: {url}")


def test_foreign_data_is_still_detectable_after_the_containers_are_removed(tmp_path):
    """The guard exists to keep volumes that hold somebody else's collections. Inspection
    talks to the stores over their published ports, so doing it after `docker compose down`
    meant it could never succeed — foreign was always empty and the guard was unreachable
    in exactly the runs it exists for."""
    run = StackAwareRun()
    http = StackAwareHttp(run, {":6333/collections": FOREIGN_QDRANT})
    rc, _, out = drive(tmp_path, [], assume_yes=True, really=False, run=run, http_get=http)

    assert rc == 0
    assert run.stack_down, "the containers step must still have run"
    assert "my_precious_data" in out, "the foreign collection must be named"
    assert "data volumes KEPT" in out
    removed = [c for c in run.calls if c["cmd"][:3] == ["docker", "volume", "rm"]]
    assert not [c for c in removed if any("arango" in a or "qdrant" in a for a in c["cmd"])], (
        "data volumes must survive an unacknowledged foreign-data finding"
    )


def test_a_clean_stack_still_deletes_when_asked(tmp_path):
    """The guard must not become a blanket refusal — an inspected, embeddington-only stack
    still honours --really-delete-data."""
    run = StackAwareRun()
    http = StackAwareHttp(run, {":6333/collections": KNOWN_QDRANT})
    _, _, out = drive(tmp_path, [], assume_yes=True, really=True, run=run, http_get=http)
    assert "volumes to delete:" in out


def test_a_stack_already_down_reports_that_it_could_not_look(tmp_path):
    """Inspecting early does not invent an answer when the stack was never running."""
    run = StackAwareRun()
    run.stack_down = True  # nothing was up when the uninstall started
    http = StackAwareHttp(run, {":6333/collections": KNOWN_QDRANT})
    _, _, out = drive(tmp_path, [], assume_yes=True, really=False, run=run, http_get=http)
    assert "EMB-61" in out


# --- the embeddington command shim + PATH block -----------------------------------------

PROFILE_BLOCK = '# added by embeddington\nexport PATH="$HOME/.local/bin:$PATH"\n'


def _seed_shim(tmp_path):
    """Our shim and a profile with our block between two lines of the user's own."""
    from installer import path_shim

    repo = tmp_path  # drive() builds the rest of the repo and uses it as home
    path_shim.write_shim(repo, repo)
    profile = repo / ".zshrc"
    profile.write_text("export A=1\n" + PROFILE_BLOCK + "alias x=y\n")
    return repo, profile


def test_uninstall_removes_shim_and_only_our_block(tmp_path):
    from installer import path_shim

    repo, profile = _seed_shim(tmp_path)
    # prompts: cron, [mcp-registration absent], path-shim, containers, embed_models, volumes,
    # state, clone
    drive(tmp_path, ["y", "n", "n", "n", "n", "n", "n"])
    assert not path_shim.shim_path(repo).exists()
    assert profile.read_text() == "export A=1\nalias x=y\n"


def test_uninstall_declining_keeps_the_shim_and_the_block(tmp_path):
    from installer import path_shim

    repo, profile = _seed_shim(tmp_path)
    before = profile.read_text()
    drive(tmp_path, ["n", "n", "n", "n", "n", "n", "n"])
    assert path_shim.shim_path(repo).exists()
    assert profile.read_text() == before


def test_unattended_uninstall_never_deletes_a_foreign_shim(tmp_path):
    from installer import path_shim

    repo = tmp_path
    shim = path_shim.shim_path(repo)
    shim.parent.mkdir(parents=True)
    shim.write_text("#!/bin/sh\necho theirs\n")
    drive(tmp_path, [], assume_yes=True)
    assert shim.read_text() == "#!/bin/sh\necho theirs\n"


def test_unattended_uninstall_removes_our_shim_but_never_edits_a_profile(tmp_path):
    from installer import path_shim

    repo, profile = _seed_shim(tmp_path)
    before = profile.read_bytes()
    rc, _, out = drive(tmp_path, [], assume_yes=True)
    assert rc == 0
    assert not path_shim.shim_path(repo).exists()
    assert profile.read_bytes() == before  # byte-identical
    assert list(tmp_path.glob(".zshrc.embeddington-bak-*")) == []  # not even a backup
    assert str(profile) in out and "by hand" in out


def test_no_prompt_is_added_when_embeddington_left_nothing(tmp_path):
    # The existing prompt order is unchanged for an install without a shim.
    rc, rec, out = drive(tmp_path, ["n", "n", "n", "n", "n"])
    assert "embeddington command" not in out


# --- Claude Desktop: named with removal steps, never edited (#164 F3) -----------------

DESKTOP_CONFIG = "Library/Application Support/Claude/claude_desktop_config.json"
OUR_DESKTOP_CONFIG = (
    '{"mcpServers": {"embeddington-local": {"command": "/x/python"}, '
    '"github": {"env": {"GITHUB_TOKEN": "sentinel-token-never-print-me"}}}}'
)


def _desktop_config(tmp_path, text):
    path = tmp_path / DESKTOP_CONFIG  # drive() uses tmp_path as home
    path.parent.mkdir(parents=True)
    path.write_text(text)
    return path


def test_darwin_with_our_desktop_entry_lists_it_and_prints_steps(tmp_path):
    path = _desktop_config(tmp_path, OUR_DESKTOP_CONFIG)
    rc, _, out = drive(tmp_path, ["n", "n", "n", "n", "n"], platform="darwin")
    assert rc == 0
    assert "Claude Desktop" in out[: out.index("Receipt")], "named in the manifest"
    assert "Settings > Extensions" in out
    assert str(path) in out and "embeddington-local" in out
    assert path.read_text() == OUR_DESKTOP_CONFIG, "uninstall never edits Desktop's config"
    assert sorted(p.name for p in path.parent.iterdir()) == [path.name], "not even a backup"
    assert "sentinel-token-never-print-me" not in out


def test_unattended_uninstall_prints_the_same_desktop_steps(tmp_path):
    path = _desktop_config(tmp_path, OUR_DESKTOP_CONFIG)
    rc, _, out = drive(tmp_path, [], assume_yes=True, platform="darwin")
    assert rc == 0
    assert "Settings > Extensions" in out and str(path) in out
    assert path.read_text() == OUR_DESKTOP_CONFIG


@pytest.mark.parametrize(
    "servers, listed",
    [(["."], True), (None, True), (["elsewhere"], False), (["gone"], True)]
    + [(["elsewhere", "gone"], True)],
    ids=["this install", "unknown", "another install", "a moved clone", "another and a moved one"],
)
def test_a_desktop_connection_without_an_entry_gives_the_extension_step(tmp_path, servers, listed):
    """Not when only another install that is still there answered: that extension isn't ours.

    One whose folder is gone, as after a move, points nowhere, whoever it belonged to.
    """
    from installer import desktop

    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    (tmp_path / "elsewhere").mkdir()
    entry = {"last_seen": "2026-12-04T12:00:00+00:00"}
    if servers is not None:
        entry["servers"] = {str(tmp_path / name): entry["last_seen"] for name in servers}
    (state / "mcp_clients.json").write_text(json.dumps({desktop.DESKTOP_CLIENT_NAMES[0]: entry}))
    rc, _, out = drive(tmp_path, ["n", "n", "n", "n", "n"], platform="darwin")
    assert rc == 0
    assert ("Settings > Extensions" in out) is listed
    assert ("embeddington in Claude Desktop" in out) is listed
    assert DESKTOP_CONFIG not in out, "no config entry to point at"


@pytest.mark.parametrize(
    "args, listed",
    [
        (["./mcp/server.py"], True),
        (["elsewhere/mcp/server.py"], False),
        (["gone/mcp/server.py"], True),
        (["emptied/mcp/server.py"], True),
        ([], True),
    ],
    ids=["this install", "another install", "a folder that is gone", "an emptied one", "a wrapper"],
)
def test_the_entry_step_is_left_out_only_for_another_install_that_is_there(tmp_path, args, listed):
    for folder in ("elsewhere", "emptied"):
        (tmp_path / folder / "mcp").mkdir(parents=True)
    (tmp_path / "elsewhere" / "mcp" / "server.py").write_text("")
    spec = {"command": "/x/start", "args": [f"{tmp_path}/{arg}" for arg in args]}
    path = _desktop_config(tmp_path, json.dumps({"mcpServers": {"embeddington-local": spec}}))
    rc, _, out = drive(tmp_path, ["n", "n", "n", "n", "n"], platform="darwin")
    assert rc == 0
    assert (str(path) in out) is listed
    assert ("Claude Desktop" in out) is listed


def test_an_extension_of_ours_beside_another_installs_entry_gives_one_step(tmp_path):
    from installer import desktop, mcp_clients

    (tmp_path / "elsewhere" / "mcp").mkdir(parents=True)
    (tmp_path / "elsewhere" / "mcp" / "server.py").write_text("")
    servers = {"embeddington-local": desktop.desktop_entry(tmp_path / "elsewhere")}
    path = _desktop_config(tmp_path, json.dumps({"mcpServers": servers}))
    env = {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
    mcp_clients.record_client(desktop.DESKTOP_CLIENT_NAMES[0], "1", server=tmp_path, env=env)
    _, _, out = drive(tmp_path, ["n", "n", "n", "n", "n"], platform="darwin")
    assert "Settings > Extensions" in out and str(path) not in out


def test_darwin_without_our_entry_or_a_connection_says_nothing_about_desktop(tmp_path):
    _desktop_config(tmp_path, '{"mcpServers": {"github": {}}}')
    rc, _, out = drive(tmp_path, ["n", "n", "n", "n", "n"], platform="darwin")
    assert rc == 0
    assert "Claude Desktop" not in out


def test_linux_never_lists_claude_desktop(tmp_path):
    _desktop_config(tmp_path, OUR_DESKTOP_CONFIG)
    rc, _, out = drive(tmp_path, ["n", "n", "n", "n", "n"], platform="linux")
    assert rc == 0
    assert "Claude Desktop" not in out


def test_another_server_on_our_port_is_not_taken_for_a_look_inside(tmp_path):
    """A tunnel on 6333 would answer for our volume: its tidy list says nothing about ours.
    With nobody to ask, the data is kept: closing the tunnel makes a real look possible."""
    from tests.installer.test_port_owner import OURS, THEIRS, inside, telemetry

    class Run(MapRun):
        def __call__(self, cmd, **kwargs):
            reply = super().__call__(cmd, **kwargs)
            return inside(OURS) if cmd[:3] == ["docker", "compose", "exec"] else reply

    def look(host_id, answers=()):
        answers = list(answers)
        http = FakeHttp(
            {":6333/collections": KNOWN_QDRANT, ":6333/telemetry": (200, telemetry(host_id))}
        )
        where = tmp_path / host_id
        where.mkdir()
        run = Run()
        said = drive(where, answers, assume_yes=not answers, really=True, run=run, http_get=http)[2]
        return said, any("volume rm" in c and "qdrant_storage" in c for c in joined(run))

    said, deleted = look(THEIRS)
    assert "EMB-61" in said and "their ports" in said
    assert "Data volumes KEPT" in said and not deleted
    said, deleted = look(OURS)
    assert "EMB-61" not in said and deleted


def _deletes_data(run):
    return any("volume rm" in c and "qdrant_storage" in c for c in joined(run))


def _locked_out():
    raise PermissionError("[HTTP 401][ERR 11] not authorized to execute this request")


class ArangoUp(FakeHttp):
    """Qdrant answers with ``collections``; something on 8529 answers too, asking for a login."""

    def __init__(self, collections):
        super().__init__({":6333/collections": collections, ":8529/": (401, "")})


def test_unattended_keeps_foreign_data_found_before_arango_refused_our_password(tmp_path):
    """What Qdrant showed was forgotten when ArangoDB then failed, and the volume deleted."""
    run = MapRun()
    http = ArangoUp(FOREIGN_QDRANT)
    kw = {"run": run, "http_get": http, "list_databases": _locked_out}
    _, _, out = drive(tmp_path, [], assume_yes=True, really=True, **kw)
    assert "my_precious_data" in out and "KEPT" in out and not _deletes_data(run)


@pytest.mark.parametrize(
    ("http", "list_databases"),
    [
        (ArangoUp(KNOWN_QDRANT), _locked_out),
        (ArangoUp((503, KNOWN_QDRANT[1])), lambda: ["technology_kg"]),
        (ArangoUp((200, "<html>")), lambda: ["technology_kg"]),
    ],
    ids=["arango-refuses-us", "qdrant-isnt-ready", "not-qdrant"],
)
def test_unattended_keeps_the_data_of_a_running_store_it_couldnt_look_into(
    tmp_path, http, list_databases
):
    """It may be another server through a tunnel, or our own with another password. Either way
    a look is possible once that is put right, and a person can still delete without one."""
    run = MapRun()
    kw = {"run": run, "http_get": http, "list_databases": list_databases}
    _, _, out = drive(tmp_path, [], assume_yes=True, really=True, **kw)
    assert "EMB-61" in out and "KEPT" in out and "without --yes" in out
    assert not _deletes_data(run)


@pytest.mark.parametrize("name", ["my code", "o'brien"])
def test_the_command_to_remove_the_clone_yourself_names_only_the_clone(tmp_path, name):
    """A person runs it as it stands: an unquoted space would delete two other folders."""
    clone = tmp_path / name / "embeddington"

    def execv(*_args):
        raise OSError("no /bin/sh")

    with pytest.raises(SetupError) as failed:
        uninstall._self_delete(
            Console(file=io.StringIO()),
            clone,
            mkstemp=lambda **kw: tempfile.mkstemp(dir=tmp_path, **kw),
            execv=execv,
        )
    command = failed.value.fix.partition("Remove the clone yourself: ")[2]
    assert shlex.split(command) == ["rm", "-rf", str(clone)]
    assert failed.value.fix_command is None


def test_the_last_words_come_after_the_clone_is_gone(tmp_path):
    """The handover's script runs, with an `rm` and a `sleep` that only say what they were given."""
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("rm", "sleep"):
        (tools / name).write_text(f'#!/bin/sh\necho "{name} $*"\n')
        (tools / name).chmod(0o700)

    def last_rows(farewell):
        said = []

        def execv(program, argv):
            how = {"env": {"PATH": str(tools)}, "capture_output": True, "text": True}
            said.append(subprocess.run([program, *argv[1:]], check=True, **how).stdout)

        uninstall._self_delete(
            Console(file=io.StringIO()),
            tmp_path / "my clone",
            mkstemp=lambda **kw: tempfile.mkstemp(dir=tmp_path, **kw),
            execv=execv,
            farewell=farewell,
        )
        rows = said[0].splitlines()
        assert f"rm -rf {tmp_path / 'my clone'}" in rows
        return rows[rows.index(next(row for row in rows if "left the building" in row)) + 2 :]

    assert last_rows(()) == []
    assert last_rows(["", "a %s `b` $c", "  the end"]) == ["", "a %s `b` $c", "  the end"]


# --- a Mac's launchd agent --------------------------------------------------------------

AGENT_ASK = "Remove the nightly-update launchd agent?"
CRON_ASK = "Remove the daily-update crontab line?"
OUR_LINE = "0 6 * * * cd /x && .venv/bin/embeddington-setup --yes\n"


def agent_file(tmp_path):
    return launchd.agent_path(tmp_path)


def receipt_line(out, start):
    return next(line for line in out.splitlines() if line.strip().startswith(start))


@pytest.mark.parametrize(
    "agent, lined", [(True, False), (False, True), (True, True), (False, False)]
)
def test_each_schedule_is_listed_only_when_it_is_there(tmp_path, agent, lined):
    if agent:
        write_agent(tmp_path)
    answers = ["n"] * (5 + agent + lined)
    _, _, out = drive(tmp_path, answers, platform="darwin", crontab=OUR_LINE if lined else "")
    assert ("nightly-update launchd agent  (1 file)" in out) is agent
    assert (AGENT_ASK in out) is agent
    assert (CRON_ASK in out) is lined
    if agent and lined:
        assert out.index(CRON_ASK) < out.index(AGENT_ASK) < out.index("Stop and remove")


def test_the_agents_item_comes_right_after_the_crontab_line(tmp_path):
    write_agent(tmp_path)
    items = uninstall.build_manifest(
        make_repo(tmp_path),
        MapRun(),
        env={},
        home=tmp_path,
        crontab_text=OUR_LINE,
        platform="darwin",
        read_clients=lambda: {},
    )
    assert [i.key for i in items][:2] == ["cron", "launchd"]
    assert items[1] == uninstall.ManifestItem(
        "launchd", "nightly-update launchd agent", "1 file", "safe"
    )


class Watching(MapRun):
    """Keeps whether the agent's file was there at each launchctl and compose call."""

    def __init__(self, home, mapping=None):
        super().__init__(mapping)
        self.home, self.saw = home, []

    def __call__(self, cmd, **kwargs):
        if cmd[0] == "launchctl" or cmd[:3] == ["docker", "compose", "down"]:
            self.saw.append((cmd[1], launchd.agent_path(self.home).exists()))
        return super().__call__(cmd, **kwargs)


def test_yes_unloads_the_job_then_deletes_the_file_before_the_clone_goes(tmp_path):
    write_agent(tmp_path)
    run = Watching(tmp_path)
    _, rec, out = drive(tmp_path, [], assume_yes=True, really=True, run=run, platform="darwin")
    assert run.saw == [("bootout", True), ("compose", False)]
    assert rec["execv"] and not agent_file(tmp_path).exists()
    assert "launchd" in receipt_line(out, "Removed:")


def test_a_no_keeps_the_agent_and_lists_it_as_kept(tmp_path):
    write_agent(tmp_path)
    run = MapRun()
    _, _, out = drive(tmp_path, ["n"] * 6, run=run, platform="darwin")
    assert agent_file(tmp_path).exists()
    assert "launchd" in receipt_line(out, "Kept:")
    assert not any(c.startswith("launchctl") for c in joined(run))


@pytest.mark.parametrize("how", ["still loaded", "no launchctl", "file stays"])
def test_an_agent_that_cant_be_removed_is_shown_and_listed_as_failed(tmp_path, monkeypatch, how):
    write_agent(tmp_path)
    monkeypatch.setitem(launchd.remove.__kwdefaults__, "sleep", lambda _s: None)
    mapping = {}
    if how == "still loaded":
        mapping["launchctl bootout"] = RunResult(5, "", "Input/output error")
    elif how == "no launchctl":
        mapping["launchctl bootout"] = RunResult(127, "", "command not found: launchctl")
    else:

        def refuse(self, missing_ok=False):
            raise PermissionError(13, "Permission denied", str(self))

        monkeypatch.setattr(Path, "unlink", refuse)
    _, _, out = drive(tmp_path, ["y"] + ["n"] * 5, run=MapRun(mapping), platform="darwin")
    assert "EMB-62" in out
    assert str(agent_file(tmp_path)) in "".join(out.split())
    assert "launchd" in receipt_line(out, "FAILED")
    assert "launchd" not in receipt_line(out, "Removed:")


@pytest.mark.parametrize("platform", ["linux", "wsl2"])
def test_off_a_mac_no_agent_is_looked_for(tmp_path, monkeypatch, platform):
    def no(*_a, **_k):
        raise AssertionError("looked for an agent")

    write_agent(tmp_path)
    monkeypatch.setattr(launchd, "present", no)
    monkeypatch.setattr(launchd, "remove", no)
    _, _, out = drive(tmp_path, [], assume_yes=True, platform=platform)
    assert "launchd" not in out


UNREAD = (
    "Your crontab couldn't be read, so an embeddington line may still be in it. "
    "Look with `crontab -e`."
)


@pytest.mark.parametrize(
    "platform, listed, said",
    [
        ("darwin", RunResult(1, "", "crontab: permission denied"), True),
        ("darwin", RunResult(0, "", ""), False),
        ("darwin", RunResult(1, "", "crontab: no crontab for me"), False),
        ("darwin", RunResult(127, "", "not found"), False),
        ("linux", RunResult(1, "", "crontab: permission denied"), False),
        ("wsl2", RunResult(1, "", "crontab: permission denied"), False),
    ],
)
def test_a_mac_hears_of_a_crontab_that_couldnt_be_read(tmp_path, platform, listed, said):
    run = without_windows(MapRun({"crontab -l": listed}))
    _, _, out = drive(tmp_path, ["n"] * 5, run=run, platform=platform, crontab=None)
    text = " ".join(out.split())
    assert (UNREAD in text) is said
    assert CRON_ASK not in text
    if said:
        assert text.index(UNREAD) < text.index("Stop and remove") < text.index("Receipt")
        assert text.index(UNREAD) < text.index("docker containers")


# --- the list on its own: what the app shows before it hands over ----------------------


def a_full_machine(folder):
    """Everything an uninstall can list is there."""
    box = Box(
        folder,
        {
            "crontab -l": RunResult(0, f"5 5 * * * mine\n{OUR_LINE}", ""),
            "claude mcp get": RunResult(0, "embeddington: here", ""),
        },
    )
    _seed_shim(box.home)
    _desktop_config(box.home, json.dumps({"mcpServers": {"embeddington-local": {}}}))
    write_agent(box.home)
    return box


EVERYWHERE = {"cron", "mcp-registration", "path-shim"}
ON_A_MAC = {"launchd", "desktop"}


@pytest.mark.parametrize(
    "machine, platform, left_there",
    [
        (Box, "linux", set()),
        (Box, "darwin", set()),
        (a_full_machine, "linux", EVERYWHERE),
        (a_full_machine, "darwin", EVERYWHERE | ON_A_MAC),
    ],
)
def test_the_survey_lists_what_the_command_lists(
    tmp_path, nothing_real, machine, platform, left_there
):
    box = machine(tmp_path / "box")
    found = uninstall.survey(box.run, box.repo, **box.where(platform))
    console = Console(file=io.StringIO(), width=500)
    box.uninstall(console, False, False, lambda: "n", platform)
    printed = console.file.getvalue().split("Stop and remove")[0].splitlines()
    assert [line for line in printed if line.startswith("  •")] == [
        f"  • {item.label}  ({item.detail})  {item.word}" for item in found.items
    ]
    assert {item.key for item in found.items} & (EVERYWHERE | ON_A_MAC) == left_there
    assert box.run.strangers == []


def test_the_survey_only_reads(tmp_path, nothing_real, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda *_a: pytest.fail("it asked something"))
    box = a_full_machine(tmp_path / "box")
    before = box.files()
    found = uninstall.survey(box.run, box.repo, **box.where("darwin"))
    assert box.files() == before
    assert capsys.readouterr() == ("", "")
    asked = {" ".join(call.split()[:2]) for call in box.run.calls}
    assert asked == {"crontab -l", "claude mcp", "du -sh"}  # no container runtime, no store
    assert found.crontab_text == f"5 5 * * * mine\n{OUR_LINE}" and not found.unseen
    assert found.desktop_steps[-1].startswith("Then quit Claude Desktop")


def test_the_survey_says_when_the_crontab_couldnt_be_read(tmp_path, nothing_real):
    box = Box(tmp_path / "box", {"crontab -l": RunResult(1, "", "crontab: permission denied")})
    found = uninstall.survey(box.run, box.repo, **box.where("darwin"))
    assert found.unseen == [uninstall.CRONTAB_UNREAD] and found.crontab_text == ""
    assert "cron" not in {item.key for item in found.items}
    assert uninstall.CRONTAB_UNREAD == UNREAD


def test_each_kind_of_item_has_its_word():
    words = {
        kind: uninstall.ManifestItem("key", "label", "detail", kind).word
        for kind in ("data", "safe", "info")
    }
    assert words == {"data": "irreversible", "safe": "recoverable", "info": "info"}


# --- what doesn't answer in time -----------------------------------------------------


def test_a_folder_that_takes_too_long_to_measure_is_listed_as_not_measured(tmp_path):
    run = Hangs(MapRun(), "du")
    rc, rec, out = drive(tmp_path, ["n"] * 5, run=run)
    assert rc == 0 and rec["rmtree"] == [] and rec["execv"] == []
    assert out.count("(size couldn't be read)") == 2  # the state folder and the clone
    looked = [(limit, alone) for cmd, limit, alone in run.calls if cmd.startswith("du ")]
    assert looked == [(uninstall.LOOK_SECONDS, True)] * 2


def test_a_folder_that_cant_be_measured_says_so_too(tmp_path):
    out = drive(tmp_path, ["n"] * 5, run=MapRun({"du -sh": RunResult(1, "", "denied")}))[2]
    assert out.count("(size couldn't be read)") == 2


def _no_names():
    """A machine whose container runtime never lists its volumes."""
    asked = MapRun()
    return Hangs(asked, "docker volume ls"), asked


def test_volumes_that_couldnt_be_listed_in_time_are_unknown_and_the_questions_stay(tmp_path):
    run, asked = _no_names()
    rc, _, out = drive(tmp_path, ["n", "y", "delete", "n", "n"], run=run)
    said = " ".join(out.split())
    assert rc == 0 and "names of the volumes couldn't be read" in said
    assert said.index("couldn't be read") < said.index("Stop and remove the containers")
    assert ("docker volume ls -q", uninstall.LOOK_SECONDS, True) in run.calls
    # A person who says yes knows which names it is about, and that they are only the usual ones.
    assert "volumes to delete: consumer_qdrant_storage, consumer_arango_data" in said
    rm = [cmd for cmd in joined(asked) if "volume rm" in cmd]
    assert rm == [
        "docker volume rm consumer_embed_models",
        "docker volume rm consumer_qdrant_storage consumer_arango_data",
    ]


def test_unattended_removes_no_volume_by_a_name_that_is_only_a_guess(tmp_path):
    """With another project name, the usual names may be another install's."""
    run, asked = _no_names()
    _, rec, out = drive(tmp_path, [], assume_yes=True, really=True, run=run)
    assert not any("volume rm" in cmd for cmd in joined(asked))
    kept = next(line for line in out.splitlines() if line.startswith("  Kept:"))
    assert "embed_models" in kept and "data_volumes" in kept
    assert "Data volumes KEPT: your container runtime didn't list its volumes" in out
    assert rec["execv"] == [] and rec["rmtree"] == [] and "clone" in kept


@pytest.mark.parametrize("really", [False, True])
def test_unattended_says_that_it_keeps_the_volumes_it_couldnt_list(tmp_path, really):
    """It asks nothing, so it must not speak of questions, nor keep the model's without a word."""
    run, asked = _no_names()
    said = " ".join(drive(tmp_path, [], assume_yes=True, really=really, run=run)[2].split())
    assert (
        "Your container runtime didn't answer within 30 seconds, so the names of the volumes "
        "couldn't be read. All of them are kept, the search model's too."
    ) in said
    assert "questions" not in said and "consumer_embed_models" not in said
    assert not any("volume rm" in cmd for cmd in joined(asked))


def test_volumes_are_listed_without_a_warning_when_the_runtime_is_only_off(tmp_path):
    run = MapRun({"docker volume ls": RunResult(1, "", "no daemon")})
    out = drive(tmp_path, ["n"] * 5, run=run)[2]
    assert "names of the volumes" not in " ".join(out.split())


# --- unattended with --really-delete-data: only what was looked into goes --------------

BOTH = ("consumer_qdrant_storage", "consumer_arango_data")
VOLUMES = ("consumer_embed_models", *BOTH)
STAYS = (
    "The containers, the search model's volume, the state folder, the embeddington command and "
    "the clone stay too, so that you can still uninstall."
)
EVERYTHING = "path-shim, containers, embed_models, data_volumes, state, clone"


def _command(*args):
    from installer import path_shim

    return path_shim.person_command(*args, env={})


NOT_OURS = ("stranger", "twin")


class Machine(MapRun):
    """A runtime with real answers about its volumes, and stores that end with the containers.

    Attributes:
        volumes: The volumes that are there.
        listing: Whether listing them "works", "fails" or comes "late".
        stores: Each store's state: "clean", "foreign" (with somebody else's data in it),
            "refused" (it doesn't let us in), "down", "stranger" (another server on its port,
            whose contents look like ours), "silent" (it answers too late), or for ArangoDB
            "twin" (a stranger that takes our password) or "starting".
        ps_fails: Whether compose can't say which services run.
        crontab: The crontab.
        in_use: The volumes that something else holds on to.
        last: The commands of the last uninstall.
    """

    def __init__(self, folder, volumes=VOLUMES, listing="works", qdrant="clean", arango="clean"):
        super().__init__()
        self.folder = folder
        self.volumes = set(volumes)
        self.listing = listing
        self.stores = {"Qdrant": qdrant, "ArangoDB": arango}
        self.in_use = set()
        self.registered = True
        self.ps_fails = False
        self.crontab = cron_line(folder)
        self.last = []
        folder.mkdir(exist_ok=True)
        _seed_shim(folder)

    def __call__(self, cmd, **how):
        reply = super().__call__(cmd, **how)
        match cmd[:3]:
            case ["claude", "mcp", "get"]:
                return RunResult(0 if self.registered else 1, "", "")
            case ["claude", "mcp", "remove"]:
                self.registered = reply.rc != 0
            case ["docker", "compose", "exec"]:  # asked only about what answers in ours' place
                return RunResult(7, "", "")
            case ["docker", "compose", "ps"] if self.ps_fails:
                return RunResult(1, "", "no answer")
            case ["docker", "compose", "ps"]:
                ours = [n for n, now in self.stores.items() if now not in ("down", *NOT_OURS)]
                services = {"Qdrant": "qdrant", "ArangoDB": "arango"}
                return RunResult(0, "\n".join(services[name] for name in ours), "")
            case ["docker", "compose", "down"]:
                for name, now in self.stores.items():
                    self.stores[name] = now if now in NOT_OURS else "down"
            case ["docker", "volume", "ls"]:
                if self.listing == "late":
                    raise runner.TimeoutExpired(cmd, how["timeout"])
                if self.listing == "fails":
                    return RunResult(1, "", "no daemon")
                return RunResult(0, "\n".join(sorted(self.volumes)), "")
            case ["docker", "volume", "rm"]:
                asked = set(cmd[3:])
                there = asked & self.volumes - self.in_use
                self.volumes -= there
                return RunResult(0 if there == asked else 1, "", "")
        return reply

    def start(self):
        """What ``embeddington start`` does, once nothing is wrong any more."""
        self.listing = "works"
        self.stores = {"Qdrant": "clean", "ArangoDB": "clean"}
        self.volumes |= {name.replace("consumer", self.project) for name in VOLUMES}

    @property
    def project(self):
        return next((name.partition("_")[0] for name in self.volumes), "consumer")

    def http(self, url, timeout=5):
        store = "Qdrant" if ":6333" in url else "ArangoDB"
        now = self.stores[store]
        if now == "silent":
            raise TimeoutError("timed out")
        if now == "starting":
            return 503, ""
        if now == "down" or (url.endswith("/telemetry") and now != "stranger"):
            raise ConnectionRefusedError("nobody there")
        if store == "ArangoDB":
            return (200 if now == "stranger" else 401), ""
        if now == "refused":
            return 401, ""
        return FOREIGN_QDRANT if now == "foreign" else KNOWN_QDRANT

    def databases(self):
        now = self.stores["ArangoDB"]
        if now == "down":
            raise ConnectionAbortedError("Can't connect to host(s) within limit (3)")
        if now in ("refused", "silent", "starting"):
            _locked_out()
        return ["technology_kg", "_system"] + ["somebody_elses"] * (now == "foreign")

    def uninstall(self, really=True, answers=None):
        """Run it, unattended without ``answers``.

        Returns:
            What was removed from disk, and the text in one line.
        """
        before = len(self.calls)
        _, rec, out = drive(
            self.folder,
            answers or [],
            assume_yes=answers is None,
            really=really,
            run=self,
            http_get=self.http,
            list_databases=self.databases,
            crontab=self.crontab,
        )
        self.last = joined(self)[before:]
        return rec, " ".join(out.split())

    def data(self):
        """The data volumes that are there."""
        return {name for name in self.volumes if not name.endswith("_embed_models")}

    def kept_it_all(self, rec):
        """Nothing it takes to look again, or to uninstall later, was touched."""
        from installer import path_shim

        touched = [cmd for cmd in self.last if "volume rm" in cmd or "compose down" in cmd]
        return (
            touched == []
            and rec == {"rmtree": [], "execv": []}
            and not list(self.folder.glob("*farewell*"))
            and bool(path_shim.owned_shims(self.folder))
        )

    def removed_it_all(self, rec):
        from installer import path_shim

        return (
            self.volumes == set()
            and rec["rmtree"] == [str(self.folder / "state")]
            and bool(rec["execv"])
            and not path_shim.owned_shims(self.folder)
        )


START = f"start embeddington ({_command('start')}), wait until it runs"
AGAIN = (
    f"then run {_command('uninstall', '--yes', '--really-delete-data')} again. Or run it without "
    "--yes, where you can delete the data unseen."
)
UNLISTED = "your container runtime didn't list its volumes"
STRANGER = "close what answers on ports 6333 and 8529 in their place"


@pytest.mark.parametrize(
    ("machine", "why", "first"),
    [
        ({"qdrant": "down", "arango": "down"}, "I couldn't look inside Qdrant and ArangoDB", ""),
        ({"arango": "down"}, "I couldn't look inside ArangoDB", ""),
        ({"qdrant": "down"}, "I couldn't look inside Qdrant", ""),
        (
            {"arango": "refused"},
            "I couldn't look inside ArangoDB",
            "check the password in consumer/.env, ",
        ),
        ({"qdrant": "stranger"}, "I couldn't look inside Qdrant and ArangoDB", f"{STRANGER}, "),
        ({"arango": "twin"}, "I couldn't look inside ArangoDB", f"{STRANGER}, "),
        ({"listing": "late"}, UNLISTED, "restart your container runtime, "),
        ({"listing": "fails"}, UNLISTED, "start your container runtime, "),
    ],
    ids=[
        "nothing runs",
        "no arango",
        "no qdrant",
        "password",
        "stranger",
        "twin",
        "late",
        "no runtime",
    ],
)
def test_data_that_wasnt_looked_into_keeps_everything_until_it_was(tmp_path, machine, why, first):
    machine = Machine(tmp_path, **machine)
    profile = (tmp_path / ".zshrc").read_bytes()
    for _ in range(2):  # the same command again changes nothing
        rec, said = machine.uninstall()
        assert machine.kept_it_all(rec) and machine.volumes == set(VOLUMES)
    assert (tmp_path / ".zshrc").read_bytes() == profile and "by hand" not in said
    assert (
        f"Data volumes KEPT: {why}, and an unattended uninstall deletes no data unseen. To "
        f"remove everything, {first}{START}, {AGAIN} {STAYS}"
    ) in said
    assert f"Kept: {EVERYTHING} " in said and "FAILED" not in said
    assert "proceed knowing" not in said

    machine.start()
    rec, said = machine.uninstall()
    assert machine.removed_it_all(rec) and "Kept: nothing" in said and "FAILED" not in said


WAIT = "wait a minute and check that `docker compose ps` answers in the consumer folder"


@pytest.mark.parametrize(
    ("why", "way"),
    [
        *((why, way) for why in ("starting", "silent") for way in ("a person", "--yes")),
        *((why, "both flags") for why in ("starting", "silent", "compose can't say")),
    ],
)
def test_a_store_that_couldnt_be_checked_isnt_called_a_stranger(tmp_path, why, way):
    """It is most likely the person's own, so closing it is the wrong advice."""
    machine = Machine(tmp_path)
    if why == "starting":
        machine.stores["ArangoDB"] = "starting"
    elif why == "silent":
        machine.stores = {"Qdrant": "silent", "ArangoDB": "silent"}
    else:
        machine.ps_fails = True
    answers = ["n"] * 8 if way == "a person" else None
    rec, said = machine.uninstall(really=way == "both flags", answers=answers)

    assert "I couldn't check that what answers on their ports is this install's" in said
    assert "another server" not in said and "close what answers" not in said
    assert machine.data() == set(BOTH)
    if way == "both flags":
        assert machine.kept_it_all(rec) and f"To remove everything, {WAIT}, {START}, " in said
    elif way == "--yes":
        assert f"Data volumes KEPT: {WAIT}, then uninstall again." in said
    else:
        assert f"{WAIT.capitalize()}, then re-run the uninstall. Or proceed knowing" in said


@pytest.mark.parametrize("way", ["a person", "--yes", "both flags"])
def test_a_stranger_is_still_called_one(tmp_path, way):
    machine = Machine(tmp_path, qdrant="stranger")
    answers = ["n"] * 8 if way == "a person" else None
    _, said = machine.uninstall(really=way == "both flags", answers=answers)
    assert "may be another server" in said and "couldn't check" not in said
    assert (STRANGER in said) is (way != "a person")


NIGHTLY, CLAUDE = "The nightly update is removed.", "Claude Code's connection is removed."


@pytest.mark.parametrize(
    ("change", "claim"),
    [
        ({}, "The nightly update and Claude Code's connection are removed."),
        ({"crontab": ""}, CLAUDE),
        ({"registered": False}, NIGHTLY),
        ({"crontab": "", "registered": False}, None),
        ({"mapping": {"crontab": RunResult(1, "", "no")}}, CLAUDE),
        ({"mapping": {"claude mcp remove": RunResult(1, "", "no")}}, NIGHTLY),
    ],
    ids=["both", "no schedule", "no claude", "neither", "schedule stays", "claude stays"],
)
def test_what_goes_all_the_same_is_named_only_when_it_went(tmp_path, change, claim):
    machine = Machine(tmp_path, qdrant="foreign")
    for name, value in change.items():
        setattr(machine, name, value)
    rec, said = machine.uninstall()
    assert machine.kept_it_all(rec)
    after = said.partition(STAYS)[2].partition(" ─")[0].strip()
    if claim is None:
        assert "removed." not in after
    else:
        assert after.startswith(claim)


@pytest.mark.parametrize(
    ("removed", "failed", "unread", "claim"),
    [
        (["cron", "launchd"], [], False, NIGHTLY),
        (["cron"], ["launchd"], False, ""),
        (["launchd"], ["cron"], False, ""),
        (["launchd"], [], True, ""),
    ],
)
def test_the_nightly_update_is_gone_only_when_nothing_of_it_may_be_left(
    removed, failed, unread, claim
):
    """A Mac can have both a crontab line and an agent, and a crontab nobody could read."""
    assert uninstall._went(removed, failed, unread) == claim


@pytest.mark.parametrize("store", ["qdrant", "arango"])
def test_foreign_data_keeps_everything_and_only_a_person_can_delete_it(tmp_path, store):
    machine = Machine(tmp_path, **{store: "foreign"})
    for _ in range(2):
        rec, said = machine.uninstall()
        assert machine.kept_it_all(rec) and machine.volumes == set(VOLUMES)
    assert {"qdrant": "my_precious_data", "arango": "somebody_elses"}[store] in said
    way = f"To delete this data too, run {_command('uninstall')}, without --yes: it asks you first."
    assert f"{way} {STAYS}" in said and f"Kept: {EVERYTHING} " in said
    assert "--really-delete-data again" not in said


def test_a_second_set_of_volumes_may_be_another_installs(tmp_path):
    """Only one of them is mounted, so only that one was looked into."""
    machine = Machine(tmp_path, volumes=[*VOLUMES, "other_qdrant_storage"])
    rec, said = machine.uninstall()
    assert machine.kept_it_all(rec) and "other_qdrant_storage" in machine.volumes
    assert "more than one volume could be Qdrant's" in said
    assert (
        "(consumer_qdrant_storage, other_qdrant_storage), and only the one in use can be looked "
        "into. One of them may be another project's: `docker volume rm NAME` removes just one, "
        "and an uninstall without --yes removes them all."
    ) in said
    way = f"To delete this data too, run {_command('uninstall')}, without --yes: it asks you first."
    assert way in said and "--really-delete-data again" not in said


def test_names_that_were_only_a_guess_never_count_as_removed(tmp_path):
    """The list failed once, and later worked without the usual names in it."""

    class Hiccup(Machine):
        def __call__(self, cmd, **how):
            reply = super().__call__(cmd, **how)
            if cmd[:3] == ["docker", "volume", "ls"]:
                self.listing = "works"
            return reply

    mine = {"mine_embed_models", "mine_qdrant_storage", "mine_arango_data"}
    machine = Hiccup(tmp_path, volumes=mine, listing="fails")
    rec, said = machine.uninstall()
    assert machine.kept_it_all(rec) and machine.volumes == mine
    assert "Removed: cron, mcp-registration Kept:" in said


def test_a_stranger_that_left_doesnt_open_the_way_to_unseen_data(tmp_path):
    """It held our port, so our own containers never started: nothing answers once it's closed."""
    machine = Machine(tmp_path, qdrant="stranger", arango="down")
    machine.uninstall()
    machine.stores["Qdrant"] = "down"
    rec, _ = machine.uninstall()
    assert machine.kept_it_all(rec) and machine.volumes == set(VOLUMES)


def test_yes_alone_first_doesnt_open_the_way_either(tmp_path):
    """It stops the containers (issue 275)."""
    machine = Machine(tmp_path, qdrant="foreign")
    machine.uninstall(really=False)
    assert machine.data() == set(BOTH) and machine.stores["Qdrant"] == "down"
    rec, said = machine.uninstall()
    assert machine.data() == set(BOTH) and rec["execv"] == []
    assert not any("volume rm" in cmd for cmd in machine.last) and "Data volumes KEPT" in said


@pytest.mark.parametrize("volumes", [(), ("consumer_embed_models",)])
def test_without_data_volumes_there_is_nothing_to_keep(tmp_path, volumes):
    machine = Machine(tmp_path, volumes=volumes, qdrant="down", arango="down")
    rec, said = machine.uninstall()
    assert machine.removed_it_all(rec) and "There are no data volumes." in said
    assert [cmd for cmd in machine.last if "volume rm" in cmd] == [
        f"docker volume rm {name}" for name in volumes
    ]
    assert "EMB-61" not in said and "FAILED" not in said and "Kept: nothing" in said


@pytest.mark.parametrize(
    ("volumes", "stores", "answering"),
    [
        ((), {}, ["Qdrant", "ArangoDB"]),
        ((), {"qdrant": "foreign"}, ["Qdrant", "ArangoDB"]),
        ((), {"qdrant": "stranger", "arango": "down"}, ["Qdrant"]),
        ((), {"qdrant": "down", "arango": "refused"}, ["ArangoDB"]),
        (BOTH[:1], {}, ["ArangoDB"]),
    ],
    ids=["clean", "foreign", "stranger", "refused", "one volume"],
)
def test_a_store_that_answers_without_a_volume_keeps_everything(
    tmp_path, volumes, stores, answering
):
    """Another container runtime is selected than the one that serves our stores."""
    machine = Machine(tmp_path, volumes=volumes, **stores)
    for _ in range(2):
        rec, said = machine.uninstall()
        assert machine.kept_it_all(rec) and machine.data() == set(volumes)
    ports = {"Qdrant": 6333, "ArangoDB": 8529}
    for store, port in ports.items():
        line = (
            f"Something answers on port {port}, {store}'s, but your container runtime has no "
            "volume for it."
        )
        assert (line in said) is (store in answering)
    assert (
        "Check which container runtime is selected (`docker context ls`), then run "
        f"{_command('uninstall', '--yes', '--really-delete-data')} again. If what answers isn't "
        f"embeddington's, run {_command('uninstall')}, without --yes: it asks about each item. "
        + STAYS
    ) in said
    assert "There are no data volumes" not in said and "asks you first" not in said
    assert ("my_precious_data" in said) is (stores.get("qdrant") == "foreign")

    machine.start()  # with the right runtime selected: all its volumes are listed
    rec, _ = machine.uninstall()
    assert machine.removed_it_all(rec)


def test_data_volumes_that_cant_be_removed_keep_the_way_to_uninstall(tmp_path):
    from installer import path_shim

    machine = Machine(tmp_path)
    machine.in_use = {"consumer_arango_data"}
    rec, said = machine.uninstall()
    assert machine.volumes == {"consumer_arango_data"}
    assert rec == {"rmtree": [], "execv": []} and path_shim.owned_shims(tmp_path)
    assert "FAILED (still present!): data_volumes" in said
    assert "Kept: path-shim, state, clone " in said and "by hand" not in said
    assert (
        "The data volumes couldn't be removed, so the state folder, the embeddington command and "
        f"the clone stay. To remove everything, stop what else uses the volumes, {START}, {AGAIN}"
    ) in said

    machine.in_use = set()
    machine.start()
    rec, said = machine.uninstall()
    assert machine.removed_it_all(rec) and "FAILED" not in said


@pytest.mark.parametrize("listing", ["works", "fails", "late"])
@pytest.mark.parametrize("volumes", [BOTH, BOTH[:1], BOTH[1:], ()], ids=["both", "q", "a", "none"])
def test_data_goes_only_when_it_was_looked_into(tmp_path, listing, volumes):
    """Every state of the two stores: either the data was seen to be ours, or everything stays."""
    states = ("clean", "foreign", "refused", "down", "stranger")
    deleted = 0
    for qdrant in states:
        for arango in (*states, "twin"):
            where = f"{qdrant}-{arango}"
            there = {"consumer_embed_models", *volumes}
            machine = Machine(tmp_path / where, there, listing, qdrant, arango)
            rec, _ = machine.uninstall()

            # A store without a volume in the list may be another runtime's: it has to be quiet.
            may = listing == "works" and all(
                now == ("clean" if name in volumes else "down")
                for name, now in zip(BOTH, (qdrant, arango), strict=True)
            )
            if may:
                assert machine.removed_it_all(rec), where
                deleted += 1
            else:
                assert machine.kept_it_all(rec) and machine.volumes == there, where
    assert deleted == (listing == "works")
