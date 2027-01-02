"""scripts/ci_windows_full.py and scripts/ci_windows_unit.py, as far as Linux can try them."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ON_A_RUNNER = {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted"}


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


full = _load("ci_windows_full")
unit = _load("ci_windows_unit")


def test_a_change_to_the_windows_side_wants_the_whole_run():
    assert full.wanted(["README.md", "installer/windows_side.py"])
    assert full.wanted(["scripts/ci_windows_full.py"])


def test_other_changes_do_not():
    assert not full.wanted(["README.md", "consumer/updater.py"])


def test_every_pattern_names_something_that_is_there():
    for pattern in full.NEEDS_IT:
        assert list(ROOT.glob(pattern)), pattern


def test_a_run_nobody_asked_a_base_for_is_wanted(capsys):  # weekly, or started by hand
    assert full.main(["--wanted", ""]) == 0
    assert capsys.readouterr().out == "wanted=true\n"


def test_it_refuses_to_run_anywhere_else():
    assert full.main([], env={}, system="nt") == 1
    assert full.main([], env=ON_A_RUNNER, system="posix") == 1


def test_on_a_windows_runner_it_does_the_whole_run(monkeypatch):
    monkeypatch.setattr(full, "prove", lambda: 7)
    assert full.main([], env=ON_A_RUNNER, system="nt") == 7


def test_asking_what_is_wanted_is_not_refused_on_linux(capsys):
    assert full.main(["--wanted", "HEAD"], env={}, system="posix") == 0
    assert capsys.readouterr().out == "wanted=false\n"


def test_a_diff_that_fails_wants_the_whole_run(capsys):
    assert full.main(["--wanted", "0" * 40]) == 0
    said = capsys.readouterr()
    assert said.out == "wanted=true\n"
    assert "git diff" in said.err


def test_no_git_at_all_wants_the_whole_run(monkeypatch, capsys):
    def missing(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(full.subprocess, "run", missing)
    assert full.main(["--wanted", "abc"]) == 0
    assert capsys.readouterr().out == "wanted=true\n"


def test_the_diff_is_from_the_base_and_keeps_old_names(monkeypatch, capsys):
    asked = []

    def played(command, **kwargs):
        asked.append((command, kwargs["cwd"]))
        return subprocess.CompletedProcess(command, 0, "installer/windows_task.py\n", "")

    monkeypatch.setattr(full.subprocess, "run", played)
    assert full.main(["--wanted", "abc"]) == 0
    assert capsys.readouterr().out == "wanted=true\n"
    assert asked == [(["git", "diff", "--name-only", "--no-renames", "abc...HEAD"], ROOT)]


@pytest.mark.parametrize("argv", [["--wanted"], ["--everything"]])
def test_other_arguments_are_not_taken(argv, monkeypatch):
    monkeypatch.setattr(full, "prove", lambda: 0)
    assert full.main(argv, env=ON_A_RUNNER, system="nt") == 2


def test_the_windows_tests_run_without_the_other_conftest_files(monkeypatch):
    asked = []

    def played(command, **kwargs):
        asked.append((command, kwargs["cwd"]))
        return subprocess.CompletedProcess(command, 5)

    monkeypatch.setattr(unit.subprocess, "run", played)
    assert unit.main() == 5
    command = [sys.executable, "-m", "pytest", "-q", "--confcutdir=tests/windows", "tests/windows"]
    assert asked == [(command, ROOT)]
