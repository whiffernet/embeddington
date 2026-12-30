"""cron.py: primitives moved here + best-effort daemon detection."""

import io
import subprocess
from pathlib import Path

import pytest
from rich.console import Console

from installer import cron
from installer.errors import SetupError  # noqa: F401  (ensures EMB-62 stays registered)
from installer.runner import RunResult
from tests.installer.conftest import FakeRun


def test_cron_line_built_from_repo_root():
    line = cron.cron_line("/opt/emb", which=lambda n: None)
    assert line.startswith("0 6 * * * cd /opt/emb &&")
    assert ".venv/bin/embeddington-setup --yes" in line
    assert "$HOME/embeddington-update.log" in line


# An empty env: the state folder is the default one, so the line has only what is under test.
NO_DOCKER = {"which": lambda n: None, "env": {}}
BREW_DOCKER = {"which": lambda n: "/opt/homebrew/bin/docker", "env": {}}


def test_the_line_carries_a_path_to_the_container_runtime():
    """cron runs with roughly /usr/bin:/bin, and on macOS every runtime lives outside it —
    Docker Desktop in /usr/local/bin, OrbStack in ~/.orbstack/bin, Colima via Homebrew in
    /opt/homebrew/bin. Without a PATH the nightly job finds no docker, cannot consent to
    installing one unattended, and dies at EMB-20 into a log nobody reads."""
    line = cron.cron_line("/opt/emb", **BREW_DOCKER)
    assert "PATH=/opt/homebrew/bin:$PATH;" in line
    assert line.index("PATH=") < line.index("cd /opt/emb"), "PATH must be set before the job"


def test_the_path_is_prepended_never_replaced():
    """cron's own PATH still has to supply sh, git and the rest."""
    assert ":$PATH" in cron.cron_line("/opt/emb", **BREW_DOCKER)


def test_no_docker_found_still_yields_a_usable_line():
    line = cron.cron_line("/opt/emb", **NO_DOCKER)
    assert "PATH=" not in line
    assert line.startswith("0 6 * * * cd /opt/emb &&")


def test_a_path_with_spaces_is_quoted():
    """Unquoted, `cd /Users/me/My Files/embeddington` hands cd two arguments and the whole
    job dies in /bin/sh before it reaches the log redirect — verified against a cron-like
    minimal environment."""
    line = cron.cron_line("/Users/me/My Files/embeddington", **NO_DOCKER)
    assert "cd '/Users/me/My Files/embeddington'" in line


def test_a_percent_in_the_path_is_escaped():
    """crontab reads a bare % as a newline, which truncates the command mid-line. Shell
    quoting does not save this one — it is crontab's own syntax, not the shell's."""
    line = cron.cron_line("/opt/50%good/emb", **NO_DOCKER)
    assert "%" in line and "50\\%good" in line.replace("\\\\", "\\")


def test_an_existing_line_is_upgraded_in_place(tmp_path):
    """Existing installs get the PATH fix on their next Update without being asked: the
    refresh rewrites whatever embeddington line is there to the current form."""
    stale = "0 6 * * * cd /opt/emb && .venv/bin/embeddington-setup --yes"
    run = FakeRun([RunResult(0, stale + "\n", ""), RunResult(0, "", "")])
    assert cron.refresh_cron_line(run, "/opt/emb") == "refreshed"
    written = [c for c in run.calls if c["cmd"][0] == "crontab" and c["cmd"][1] != "-l"]
    assert written, "the crontab must actually be rewritten"


def test_cron_line_is_full_unattended_update():
    line = cron.cron_line("/opt/emb", **NO_DOCKER)
    assert ".venv/bin/embeddington-setup --yes" in line
    assert "embeddington-consume" not in line
    assert line.startswith("0 6 * * * cd /opt/emb")


def test_markers_match_old_and_new_lines():
    old = "0 6 * * * cd /x && .venv/bin/embeddington-consume update >> log 2>&1"
    new = cron.cron_line("/x", **NO_DOCKER)
    assert cron.cron_line_present(lambda c: RunResult(0, old + "\n", "")) is True
    assert cron.cron_line_present(lambda c: RunResult(0, new + "\n", "")) is True
    assert cron.strip_cron_lines(old + "\nkeep me\n" + new + "\n") == "keep me\n"


def test_strip_removes_only_embeddington_lines():
    tab = "MAILTO=x\n0 6 * * * cd /a && .venv/bin/embeddington-consume update\n0 7 * * * backup\n"
    out = cron.strip_cron_lines(tab)
    assert "embeddington-consume" not in out
    assert "MAILTO=x" in out and "backup" in out


def test_daemon_running_true_when_pgrep_cron_hits():
    run = FakeRun([RunResult(0, "1234", "")])  # pgrep -x cron -> found
    assert cron.cron_daemon_running(run) is True


def test_daemon_running_true_via_crond():
    # pgrep cron miss, pgrep crond hit
    run = FakeRun([RunResult(1, "", ""), RunResult(0, "999", "")])
    assert cron.cron_daemon_running(run) is True


def test_daemon_running_falls_back_to_systemctl():
    # pgrep absent (127) x2, then systemctl is-active cron -> active (rc 0)
    run = FakeRun([RunResult(127, "", ""), RunResult(127, "", ""), RunResult(0, "active", "")])
    assert cron.cron_daemon_running(run) is True


def test_daemon_running_false_when_nothing_confirms():
    run = FakeRun([RunResult(1, "", "")] * 4)  # pgrep x2 miss, systemctl x2 inactive
    assert cron.cron_daemon_running(run) is False


def console():
    return Console(file=io.StringIO(), force_terminal=False, width=100)


class CronRun:
    """FakeRun that ALSO captures the crontab body at call time.

    install_cron writes a tempfile, runs `crontab <path>`, then unlinks it in a finally —
    so a read-after-return helper would find the file gone. This fake reads the file the
    instant `crontab <path>` is invoked (before the unlink), into ``self.written``.
    Results are a queue, returned in order like FakeRun.
    """

    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])
        self.written = None

    def __call__(self, cmd, *, cwd=None, env=None, timeout=None, stream=False):
        self.calls.append({"cmd": list(cmd), "cwd": cwd, "stream": stream})
        if cmd[:1] == ["crontab"] and len(cmd) == 2 and cmd[1] != "-l":
            with open(cmd[1]) as fh:
                self.written = fh.read()  # capture the written body before unlink
        return self.results.pop(0) if self.results else RunResult(0, "", "")


def test_assume_yes_skips_without_touching_crontab():
    run = CronRun()

    def explode():
        raise AssertionError("assume_yes must not read input")

    out = cron.install_cron(console(), run, "/opt/emb", assume_yes=True, input_fn=explode)
    assert out == "skipped-unattended"
    assert run.calls == []  # no crontab -l, no write


def test_declined_writes_nothing_and_no_emb62():
    c = console()
    run = CronRun()
    out = cron.install_cron(c, run, "/opt/emb", assume_yes=False, input_fn=lambda: "n")
    assert out == "declined"
    assert not any(call["cmd"][:1] == ["crontab"] for call in run.calls)
    assert "EMB-62" not in c.file.getvalue()  # a declined user must not see a write error


def test_accepted_installs_exactly_one_line_daemon_up():
    # crontab -l (empty), crontab <file> ok, pgrep cron -> up
    run = CronRun(
        [RunResult(1, "", "no crontab for user"), RunResult(0, "", ""), RunResult(0, "1", "")]
    )
    out = cron.install_cron(console(), run, "/opt/emb", assume_yes=False, input_fn=lambda: "y")
    assert out == "installed"
    assert run.written.count(cron.cron_line("/opt/emb")) == 1
    assert run.written == cron.cron_line("/opt/emb") + "\n"  # exact body, no leading blank


def test_idempotent_refreshes_existing_line_and_keeps_foreign():
    existing = (
        "MAILTO=x\n0 6 * * * cd /OLD && .venv/bin/embeddington-consume update\n0 7 * * * backup\n"
    )
    run = CronRun([RunResult(0, existing, ""), RunResult(0, "", ""), RunResult(0, "1", "")])
    out = cron.install_cron(console(), run, "/opt/emb", assume_yes=False, input_fn=lambda: "y")
    assert out == "installed"
    # Exact body: foreign lines preserved in order, single refreshed embeddington line last,
    # no duplicate and no accumulated blank line (guards a dropped .rstrip("\n")).
    assert run.written == ("MAILTO=x\n0 7 * * * backup\n" + cron.cron_line("/opt/emb") + "\n")


def test_daemon_down_reports_installed_cron_down():
    # crontab -l ok(empty), write ok, pgrep cron/crond miss, systemctl inactive x2
    run = CronRun(
        [
            RunResult(0, "", ""),
            RunResult(0, "", ""),
            RunResult(1, "", ""),
            RunResult(1, "", ""),
            RunResult(3, "", ""),
            RunResult(3, "", ""),
        ]
    )
    out = cron.install_cron(
        console(), run, "/opt/emb", assume_yes=False, input_fn=lambda: "y", platform="linux"
    )
    assert out == "installed-cron-down"


def test_a_mac_never_reports_a_missing_daemon():
    """macOS starts cron once a crontab exists (cron(8)): looking right away proves nothing."""

    def run(cmd, **kw):
        assert cmd[0] == "crontab", f"asked for the daemon: {cmd}"
        return RunResult(0, "", "")

    out = cron.install_cron(
        console(), run, "/opt/emb", assume_yes=False, input_fn=lambda: "y", platform="darwin"
    )
    assert out == "installed"
    assert cron.install_cron_line(run, "/x", platform="darwin") == "installed"


def test_no_crontab_binary_returns_no_crontab():
    run = CronRun([RunResult(127, "", "command not found: crontab")])
    out = cron.install_cron(console(), run, "/opt/emb", assume_yes=False, input_fn=lambda: "y")
    assert out == "no-crontab"
    # exactly the one `crontab -l` probe was made, and NO write (len-2 crontab call that isn't -l)
    assert run.calls == [{"cmd": ["crontab", "-l"], "cwd": None, "stream": False}]
    assert not any(
        c["cmd"][:1] == ["crontab"] and len(c["cmd"]) == 2 and c["cmd"][1] != "-l"
        for c in run.calls
    )


def test_write_failure_is_not_installed_and_warns_emb62():
    c = console()
    run = CronRun([RunResult(0, "", ""), RunResult(1, "", "crontab: cannot write")])
    out = cron.install_cron(c, run, "/opt/emb", assume_yes=False, input_fn=lambda: "y")
    assert out == "failed"  # not "declined": they said yes
    assert "EMB-62" in c.file.getvalue()


def test_tempfile_is_cleaned_up_after_install():
    import os

    run = CronRun([RunResult(0, "", ""), RunResult(0, "", ""), RunResult(0, "1", "")])
    cron.install_cron(console(), run, "/opt/emb", assume_yes=False, input_fn=lambda: "y")
    write_calls = [
        c["cmd"][1]
        for c in run.calls
        if c["cmd"][:1] == ["crontab"] and len(c["cmd"]) == 2 and c["cmd"][1] != "-l"
    ]
    assert write_calls and not os.path.exists(write_calls[0])


def test_cron_line_present_detects_marker():
    present = cron.cron_line_present(
        lambda cmd: RunResult(0, "0 6 * * * cd /x && embeddington-consume update\n", "")
    )
    assert present is True

    absent = cron.cron_line_present(lambda cmd: RunResult(0, "0 5 * * * some-other-job\n", ""))
    assert absent is False

    no_crontab = cron.cron_line_present(lambda cmd: RunResult(1, "", "no crontab for user"))
    assert no_crontab is False

    no_binary = cron.cron_line_present(lambda cmd: RunResult(127, "", "command not found: crontab"))
    assert no_binary is False


def test_refresh_replaces_old_line_without_prompt(tmp_path):
    from pathlib import Path

    old = (
        "0 6 * * * cd /x && set -a && . consumer/.env && set +a && "
        ".venv/bin/embeddington-consume update >> $HOME/embeddington-update.log 2>&1"
    )
    written = {}

    def run(cmd, **kw):
        if cmd == ["crontab", "-l"]:
            return RunResult(0, old + "\n", "")
        if cmd[0] == "crontab":
            written["tab"] = Path(cmd[1]).read_text()
            return RunResult(0, "", "")
        return RunResult(0, "", "")

    assert cron.refresh_cron_line(run, "/x") == "refreshed"
    assert "embeddington-setup --yes" in written["tab"]
    assert "embeddington-consume update" not in written["tab"]


def test_refresh_unchanged_writes_nothing():
    current = cron.cron_line("/x")
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return RunResult(0, current + "\n", "")

    assert cron.refresh_cron_line(run, "/x") == "unchanged"
    assert calls == [["crontab", "-l"]]


def test_refresh_absent_when_no_embeddington_line():
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return RunResult(0, "0 5 * * * some-other-job\n", "")

    assert cron.refresh_cron_line(run, "/x") == "absent"
    assert calls == [["crontab", "-l"]]


def test_refresh_absent_when_no_crontab_binary():
    assert cron.refresh_cron_line(lambda cmd, **kw: RunResult(127, "", "no crontab"), "/x") == (
        "absent"
    )


def test_installed_time_reads_minute_and_hour_zero_padded():
    line = "30 7 * * * cd /x && .venv/bin/embeddington-setup --yes >> $HOME/embeddington-update.log"
    assert cron.installed_time(lambda c: RunResult(0, "MAILTO=a\n" + line + "\n", "")) == "07:30"
    assert cron.installed_time(lambda c: RunResult(0, cron.cron_line("/x") + "\n", "")) == "06:00"


def test_installed_time_is_none_without_a_usable_line():
    assert cron.installed_time(lambda c: RunResult(1, "", "no crontab")) is None
    assert cron.installed_time(lambda c: RunResult(0, "0 1 * * * other\n", "")) is None
    assert (
        cron.installed_time(lambda c: RunResult(0, "*/5 * * * * embeddington-setup\n", "")) is None
    )
    assert (
        cron.installed_time(lambda c: RunResult(0, "61 25 * * * embeddington-setup\n", "")) is None
    )
    assert (
        cron.installed_time(lambda c: RunResult(0, "# 0 6 * * * embeddington-setup\n", "")) is None
    )


def test_installed_time_never_raises():
    def boom(_cmd):
        raise OSError("no crontab binary")

    assert cron.installed_time(boom) is None


# ---- Task 4: the time is a parameter --------------------------------------------------

DEFAULT_LINE = (
    "0 6 * * * cd /opt/emb && set -a && . consumer/.env && set +a && "
    ".venv/bin/embeddington-setup --yes >> $HOME/embeddington-update.log 2>&1"
)


def test_cron_line_default_unchanged():
    assert cron.cron_line("/opt/emb", **NO_DOCKER) == DEFAULT_LINE
    assert cron.cron_line("/opt/emb", time="06:00", **NO_DOCKER) == DEFAULT_LINE


def test_cron_line_honours_time():
    line = cron.cron_line("/opt/emb", time="07:05", **NO_DOCKER)
    assert line == DEFAULT_LINE.replace("0 6 * * *", "5 7 * * *")
    assert cron.cron_line("/opt/emb", time="23:59", **NO_DOCKER).startswith("59 23 * * * ")


def test_normalize_time_rejects_bad_times():
    assert cron.normalize_time(" 6:30 ") == "06:30"
    for bad in ("24:00", "6", "06:60", "noon", ""):
        try:
            cron.normalize_time(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad!r} should be rejected")


def test_refresh_keeps_the_existing_time_by_default(tmp_path):
    stale = "30 7 * * * cd /x && .venv/bin/embeddington-setup --yes"
    written = {}

    def run(cmd, **kw):
        if cmd == ["crontab", "-l"]:
            return RunResult(0, stale + "\n", "")
        written["tab"] = __import__("pathlib").Path(cmd[1]).read_text()
        return RunResult(0, "", "")

    assert cron.refresh_cron_line(run, "/x", **NO_DOCKER) == "refreshed"
    assert written["tab"].startswith("30 7 * * * cd /x")


def test_refresh_with_a_time_rewrites_only_the_time():
    current = cron.cron_line("/x", **NO_DOCKER)
    written = {}

    def run(cmd, **kw):
        if cmd == ["crontab", "-l"]:
            return RunResult(0, "MAILTO=a\n" + current + "\n", "")
        written["tab"] = __import__("pathlib").Path(cmd[1]).read_text()
        return RunResult(0, "", "")

    assert cron.refresh_cron_line(run, "/x", time="09:15", **NO_DOCKER) == "refreshed"
    assert written["tab"] == "MAILTO=a\n" + cron.cron_line("/x", time="09:15", **NO_DOCKER) + "\n"


def test_install_cron_line_writes_and_reports_the_daemon(tmp_path):
    seen = {}

    def run(cmd, **kw):
        if cmd == ["crontab", "-l"]:
            return RunResult(1, "", "no crontab for me")
        if cmd[0] == "crontab":
            seen["tab"] = __import__("pathlib").Path(cmd[1]).read_text()
        return RunResult(0, "", "")

    assert cron.install_cron_line(run, "/x", time="08:00", **NO_DOCKER) == "installed"
    assert seen["tab"] == cron.cron_line("/x", time="08:00", **NO_DOCKER) + "\n"


def test_install_cron_line_raises_emb62_when_the_write_fails():
    def run(cmd, **kw):
        return (
            RunResult(1, "", "denied")
            if cmd[0] == "crontab" and cmd[1] != "-l"
            else (RunResult(1, "", ""))
        )

    try:
        cron.install_cron_line(run, "/x")
    except SetupError as err:
        assert err.code == "EMB-62"
    else:
        raise AssertionError("expected EMB-62")


def test_remove_cron_lines_keeps_everything_else():
    written = {}
    tab = "MAILTO=a\n" + cron.cron_line("/x", **NO_DOCKER) + "\n0 1 * * * backup\n"

    def run(cmd, **kw):
        if cmd == ["crontab", "-l"]:
            return RunResult(0, tab, "")
        written["tab"] = __import__("pathlib").Path(cmd[1]).read_text()
        return RunResult(0, "", "")

    assert cron.remove_cron_lines(run) == "removed"
    assert written["tab"] == "MAILTO=a\n0 1 * * * backup\n"
    assert (
        cron.remove_cron_lines(lambda c, **kw: RunResult(0, "0 1 * * * backup\n", "")) == "absent"
    )
    assert cron.remove_cron_lines(lambda c, **kw: RunResult(1, "", "No crontab for e")) == "absent"


# ---- never rewrite a crontab we could not read ------------------------------------------

UNREADABLE = RunResult(1, "", "crontab: permission denied")


class Tab:
    """A runner whose `crontab -l` gives a fixed result; records every crontab write."""

    def __init__(self, listing):
        self.listing, self.writes = listing, []

    def __call__(self, cmd, **kw):
        if cmd == ["crontab", "-l"]:
            return self.listing
        if cmd[0] == "crontab":
            self.writes.append(cmd)
        return RunResult(0, "", "")


def test_no_crontab_for_user_installs_fine():
    run = Tab(RunResult(1, "", "no crontab for e"))
    assert cron.install_cron_line(run, "/x", which=lambda n: None) == "installed"
    assert len(run.writes) == 1


def test_unreadable_crontab_is_never_written_over():
    for call in (
        lambda run: cron.install_cron_line(run, "/x"),
        lambda run: cron.remove_cron_lines(run),
    ):
        run = Tab(UNREADABLE)
        try:
            call(run)
        except SetupError as err:
            assert err.code == "EMB-62"
            assert "permission denied" in err.friendly and "exited 1" in err.friendly
        else:
            raise AssertionError("expected EMB-62")
        assert run.writes == []
    run = Tab(UNREADABLE)
    assert cron.refresh_cron_line(run, "/x") == "failed"
    assert run.writes == []


def test_wizard_install_cron_shows_emb62_and_writes_nothing():
    run = Tab(UNREADABLE)
    out = io.StringIO()
    result = cron.install_cron(
        Console(file=out, width=120), run, "/x", assume_yes=False, input_fn=lambda _p="": "y"
    )
    assert result == "failed" and run.writes == []
    assert "EMB-62" in out.getvalue()


def test_a_commented_line_is_not_a_live_schedule():
    commented = "# 0 6 * * * cd /x && .venv/bin/embeddington-setup --yes\n"
    run = Tab(RunResult(0, commented, ""))
    assert cron.cron_line_present(run) is False
    assert cron.installed_time(run) is None
    assert cron.refresh_cron_line(run, "/x") == "absent"
    assert cron.remove_cron_lines(run) == "absent"
    assert run.writes == []
    # stripping still takes our commented lines out when we rewrite or uninstall
    assert cron.strip_cron_lines(commented + "keep\n") == "keep\n"


# ---- the state folder (issue 172) -----------------------------------------------------


class StoredCrontab:
    """`crontab -l` reads ``tab``; `crontab FILE` replaces it."""

    def __init__(self, tab):
        self.tab = tab

    def __call__(self, cmd, **_kw):
        if cmd == ["crontab", "-l"]:
            return RunResult(0, self.tab, "")
        if cmd[0] == "crontab":
            self.tab = Path(cmd[1]).read_text()
        return RunResult(0, "", "")


@pytest.mark.parametrize(
    ("env", "folder"),
    [
        ({"EMBEDDINGTON_HOME": "/data/emb"}, "/data/emb"),
        ({"XDG_DATA_HOME": "/data/xdg"}, "/data/xdg/embeddington"),
        ({"EMBEDDINGTON_HOME": "/data/emb", "XDG_DATA_HOME": "/data/xdg"}, "/data/emb"),
    ],
)
def test_the_line_names_a_state_folder_that_is_not_the_default(env, folder):
    """cron sees none of the shell's variables: without this the nightly run looks in the
    default folder, finds no cursor there and stops at EMB-43, every night."""
    line = cron.cron_line("/opt/emb", which=lambda n: None, env=env, home="/home/me")
    assert line == DEFAULT_LINE.replace(
        ".venv/bin/embeddington-setup", f"EMBEDDINGTON_HOME={folder} .venv/bin/embeddington-setup"
    )


def test_the_default_state_folder_adds_nothing_however_it_is_spelled():
    for env in (
        {},
        {"EMBEDDINGTON_HOME": "/home/me/.local/share/embeddington"},
        {"XDG_DATA_HOME": "/home/me/.local/share"},
    ):
        line = cron.cron_line("/opt/emb", which=lambda n: None, env=env, home="/home/me")
        assert line == DEFAULT_LINE


def test_the_line_reads_this_process_environment_by_default(monkeypatch):
    monkeypatch.setenv("EMBEDDINGTON_HOME", "/data/emb")
    assert " EMBEDDINGTON_HOME=/data/emb .venv/bin/" in cron.cron_line("/opt/emb")


def test_a_real_shell_runs_the_line_with_that_state_folder(tmp_path):
    """The whole line, run the way cron runs it: /bin/sh, almost no environment."""
    clone, state = tmp_path / "my clone", tmp_path / "50% of it's mine"
    (clone / ".venv/bin").mkdir(parents=True)
    (clone / "consumer").mkdir()
    # The line wins over a copy left in consumer/.env, which it reads first.
    (clone / "consumer/.env").write_text("ARANGO_ROOT_PASSWORD=x\nEMBEDDINGTON_HOME=/stale\n")
    setup = clone / ".venv/bin/embeddington-setup"
    setup.write_text('#!/bin/sh\nprintf "%s|%s" "$EMBEDDINGTON_HOME" "$1"\n')
    setup.chmod(0o755)
    line = cron.cron_line(clone, env={"EMBEDDINGTON_HOME": str(state)}, home=tmp_path)
    command = line.split(" ", 5)[5].replace(r"\%", "%")  # what cron hands to the shell
    subprocess.run(
        ["/bin/sh", "-c", command],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
        check=True,
    )
    assert (tmp_path / "embeddington-update.log").read_text() == f"{state}|--yes"


def test_an_older_line_learns_the_state_folder_and_keeps_its_time():
    run = StoredCrontab("MAILTO=a\n30 7 * * * cd /x && .venv/bin/embeddington-setup --yes\n")
    custom = {"which": lambda n: None, "env": {"XDG_DATA_HOME": "/data/xdg"}}
    assert cron.refresh_cron_line(run, "/x", **custom) == "refreshed"
    assert run.tab == "MAILTO=a\n" + cron.cron_line("/x", time="07:30", **custom) + "\n"
    assert "EMBEDDINGTON_HOME=/data/xdg/embeddington" in run.tab
    # The nightly run itself has only what the line gave it, and must not take it out again.
    tonight = {"which": lambda n: None, "env": {"EMBEDDINGTON_HOME": "/data/xdg/embeddington"}}
    assert cron.refresh_cron_line(run, "/x", **tonight) == "unchanged"


def test_a_new_line_names_the_state_folder():
    run = StoredCrontab("")
    custom = {"which": lambda n: None, "env": {"EMBEDDINGTON_HOME": "/data/emb"}}
    assert cron.install_cron_line(run, "/x", **custom) == "installed"
    assert run.tab == cron.cron_line("/x", **custom) + "\n"


def test_the_question_can_default_to_no():
    """For someone who turned the nightly update off: Enter must not turn it back on."""
    run = StoredCrontab("")
    asked = console()
    out = cron.install_cron(asked, run, "/x", assume_yes=False, input_fn=lambda: "", default=False)
    assert out == "declined" and run.tab == ""
