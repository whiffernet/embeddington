"""An older version's update onto the files of today, from its first step to the new one's last.

The old trees come from this repo's tags. CI checks out one commit without them, and skips these:
`test_handover` looks there at what they rest on. Each test makes a clone of its own, and
`old_program` runs it: git and the exec are real, and everything else of the computer is refused.
"""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PROGRAM = Path(__file__).with_name("old_program.py")
VERSIONS = ("v0.14.22", "v0.14.40", "v0.14.57", "v0.14.58", "v0.14.63")
SENTENCE = "The new version is in. The update now starts again with it."
WHO = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")


def git(folder, *args, **how):
    """Run git in ``folder`` without this computer's settings, and return what it says."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
    done = subprocess.run(
        ["git", "-C", folder, *WHO, *args], check=True, capture_output=True, env=env, **how
    )
    return done.stdout


def line(folder, *args):
    return git(folder, *args).decode().strip()


@pytest.fixture(scope="module", params=VERSIONS)
def published(request, tmp_path_factory):
    """A repo whose ``main`` has the old version's files, and then today's: its folder."""
    tag = request.param
    try:
        old = git(REPO, "archive", "--format=tar", f"refs/tags/{tag}")
    except (OSError, subprocess.CalledProcessError):
        pytest.skip(f"the tag {tag} isn't in this checkout")
    folder = tmp_path_factory.mktemp("published")
    git(folder, "init", "-q", "-b", "main")
    subprocess.run(["tar", "-x", "-C", folder], input=old, check=True)
    git(folder, "add", "-A", "-f")
    git(folder, "commit", "-q", "-m", tag)
    for path in folder.iterdir():
        if path.name != ".git":
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    names = git(REPO, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    for name in filter(None, names.decode().split("\0")):
        if (REPO / name).is_file():
            (folder / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(REPO / name, folder / name)
    git(folder, "add", "-A", "-f")
    git(folder, "commit", "-q", "-m", "today")
    return folder


@pytest.fixture
def update(published, tmp_path):
    """Run one command of the old version; returns the process, its runs and the two commits."""
    clone, state = tmp_path / "clone", tmp_path / "state"
    git(tmp_path, "clone", "-q", published, clone)
    git(clone, "reset", "-q", "--hard", "HEAD~1")
    before = line(clone, "rev-parse", "HEAD")
    (state / "releases").mkdir(parents=True)
    (state / "releases" / "state.json").write_text("{}")  # an install with releases
    (clone / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=not-a-real-one\n")

    def run(entry, *args):
        env = {
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            "EMBEDDINGTON_HOME": str(state),
            "EMBEDDINGTON_PROGRESS_FILE": str(tmp_path / "steps"),
            "WORLD": str(tmp_path),
            "CLONE": str(clone),
            "ENTRY": entry,
        }
        done = subprocess.run(
            [sys.executable, "-P", PROGRAM, *args],
            cwd=tmp_path,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
        ran = [json.loads(text) for text in (tmp_path / "ran").read_text().splitlines()]
        return done, ran, before, line(clone, "rev-parse", "HEAD")

    run.published, run.steps, run.folder = published, tmp_path / "steps", tmp_path
    return run


def looks_well(update, done, ran, before, after):
    """The old run handed over, the new one did the whole update, and nobody saw an error."""
    said = done.stdout + done.stderr
    assert "Traceback" not in said, said
    assert [run["old"] for run in ran] == [True, False], said
    old, new = ran
    assert new["pid"] == old["pid"]  # whoever waits for it, or stops it, still has the right one
    assert new["argv"] == old["argv"]
    assert (old["since"], new["since"]) == (None, before)
    assert "record_update" not in old["order"] and "record_update" in new["order"]
    assert "resync_venv" in new["order"]  # pyproject.toml changed, though not in this run's pull
    assert after == line(update.published, "rev-parse", "main")
    assert said.count(SENTENCE) == 1


def test_the_nightly_run(update):
    done, *rest = update("setup", "--yes")
    looks_well(update, done, *rest)
    assert done.returncode == 0
    # A log file gets both halves, in order.
    assert done.stdout.index("Local stack") < done.stdout.index(SENTENCE)
    assert "Receipt" in done.stdout[done.stdout.index(SENTENCE) :]


def test_the_apps_run(update):
    done, *rest = update("command", "update", "--yes", "--json")
    looks_well(update, done, *rest)
    document = json.loads(done.stdout)  # one document, and nothing before it
    assert (document["kind"], document["ok"]) == ("update-result", True)
    assert done.returncode == document["exit_code"]
    steps = [json.loads(text) for text in update.steps.read_text().splitlines()]
    assert (steps[0]["step"], steps[-1]["step"]) == ("code", "receipt")


def test_the_apps_run_with_answers(update):
    """The setup screens update this way: the answers' file has to be there for the new run too."""
    answers = update.folder / "answers.json"
    answers.write_text(json.dumps({"mode": "update"}))
    done, *rest = update("command", "install", "--answers", str(answers), "--json")
    looks_well(update, done, *rest)
    assert json.loads(done.stdout)["kind"] == "install-result"
