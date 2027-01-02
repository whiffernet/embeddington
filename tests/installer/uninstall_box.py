"""A made-up machine for the tests that go through an uninstall. Nothing on it is real.

`Box` is a clone, a home and a state folder in one temporary folder, and a `StrictRun` that
answers only the commands it was told about. It starts no program and deletes nothing: what the
uninstall wants deleted is written down.
"""

import tempfile
from pathlib import Path

from installer import uninstall
from installer.runner import RunResult
from tests.installer.conftest import FakeHttp

VOLUMES = ("consumer_qdrant_storage", "consumer_arango_data", "consumer_embed_models")
# What an uninstall asks a computer before its first question, and how this one answers.
READS = {
    "crontab -l": RunResult(1, "", "no crontab for you"),
    "claude mcp get": RunResult(1, "", "no server found"),
    "du -sh": RunResult(0, "12K\tthere\n", ""),
    "docker volume ls -q": RunResult(0, "\n".join(VOLUMES), ""),
    "git stash list": RunResult(0, "", ""),
    "git status --porcelain": RunResult(0, "", ""),
}
DELETE_DATA = "docker volume rm consumer_qdrant_storage consumer_arango_data"
# In this order: containers, search model's volume, your data (typed), state folder, clone (typed).
QUESTIONS = 5


class StrictRun:
    """Stands in for `installer.runner.run`; a command it wasn't told about is an error.

    Attributes:
        answers: The start of a command -> its `RunResult`.
        calls: Every command it was given, as one line.
        strangers: The ones it had no answer for. Tests check that this is empty: a caller may
            swallow the error.
    """

    def __init__(self, answers):
        self.answers = dict(answers)
        self.calls = []
        self.strangers = []

    def __call__(self, cmd, **_how):
        line = " ".join(str(part) for part in cmd)
        self.calls.append(line)
        for start, result in self.answers.items():
            if line.startswith(start):
                return result
        self.strangers.append(line)
        raise AssertionError(f"nobody told the fake about: {line}")


class Box:
    """The machine.

    Attributes:
        repo, home, state: The clone, the home and the state folder, all in ``folder``.
        run: The `StrictRun`.
        deleted: The folders the uninstall wanted deleted, the clone's own handover included.
        farewell: The lines that the handover prints once the clone is gone.
    """

    def __init__(self, folder, answers=None):
        self.folder = Path(folder)
        self.repo, self.home, self.state = (
            self.folder / name for name in ("repo", "home", "state")
        )
        for place in (self.repo / "consumer", self.home, self.state):
            place.mkdir(parents=True, exist_ok=True)
        (self.repo / "consumer" / ".env").write_text("COMPOSE_PROJECT_NAME=consumer\n")
        (self.state / ".cursor").write_text("abc\n")
        self.run = StrictRun({**READS, **(answers or {})})
        self.deleted = []
        self.farewell = []

    def where(self, platform="linux"):
        """The keywords that keep `installer.uninstall` on this machine."""
        env = {"EMBEDDINGTON_HOME": str(self.state), "HOME": str(self.home)}
        return {"env": env, "home": self.home, "platform": platform}

    def uninstall(self, console, assume_yes, really, input_fn, platform="linux"):
        """The ``run_uninstall`` step of `installer.cli`, on this machine."""
        collections = '{"result": {"collections": [{"name": "technology"}]}}'
        return uninstall.run_uninstall(
            console,
            self.run,
            self.repo,
            assume_yes=assume_yes,
            really_delete_data=really,
            **self.where(platform),
            http_get=FakeHttp({":6333/collections": (200, collections)}),
            list_databases=lambda: ["technology_kg", "_system"],
            input_fn=input_fn,
            rmtree=lambda place: self.deleted.append(str(place)),
            execv=lambda _program, argv: self._hands_over(argv),
            mkstemp=lambda suffix="", prefix="": tempfile.mkstemp(suffix, prefix, self.folder),
        )

    def _hands_over(self, argv):
        _shell, _script, clone, *self.farewell = argv
        self.deleted.append(clone)

    def files(self):
        """Every file there is, with its text."""
        return {str(p): p.read_text() for p in sorted(self.folder.rglob("*")) if p.is_file()}
