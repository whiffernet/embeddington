"""An unattended run on a computer that just started: the stores may still be loading.

`cli.main` runs with the real `state.detect_state`; the container runtime, the stores and every
step are fakes, and the state folder is tmp_path.
"""

import subprocess
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from qdrant_client.http.exceptions import UnexpectedResponse

from consumer import state_paths
from installer import cli, errors, state
from installer.runner import RunResult
from tests.installer.conftest import arango_error
from tests.installer.test_cli import ALL_GOOD, Recorder, console, make_deps

ALL = "qdrant\narango\nembed\n"


class Night:
    """A computer whose containers and stores come up when they are started and waited for."""

    def __init__(self, tmp_path, *, running=ALL, answers=False, counts=(5, 5), wakes=True):
        self.running, self.answers, self.counts, self.wakes = running, answers, counts, wakes
        self.repo, self.env = tmp_path / "clone", {"EMBEDDINGTON_HOME": str(tmp_path / "state")}
        self.home, self.refuses, self.qdrant_refuses = tmp_path, False, False
        (self.repo / "consumer").mkdir(parents=True)
        (self.repo / "consumer" / ".env").write_text("ARANGO_ROOT_PASSWORD=x\n")
        cursor = state_paths.default_cursor_path(self.env, tmp_path)
        cursor.parent.mkdir(parents=True, exist_ok=True)
        cursor.write_text("abc\n")
        self.cursor, self.rec = cursor, Recorder()
        self.deps = make_deps(self.rec)
        self.deps.update(detect_state=self.detect, compose_up=self.start)
        self.deps.update(wait_for_stores=self.wait, wait_for_services=self.wait_for_all)
        self.out, self.steps = console(), []

    def docker(self, cmd, **_how):
        return RunResult(0, self.running if "ps" in cmd else "", "")

    def count(self, which):
        def ask():
            if which and self.refuses:
                raise arango_error(401)
            if not which and self.qdrant_refuses:
                raise UnexpectedResponse(401, "Unauthorized", b"", httpx.Headers())
            if not self.answers:
                raise OSError("connection refused")
            return self.counts[which]

        return ask

    def detect(self, _console):
        self.rec.order.append("state")
        how = {"env": self.env, "home": self.home}
        return state.detect_state(self.repo, self.docker, self.count(0), self.count(1), **how)

    def start(self, _console):
        self.rec.order.append("compose")
        self.running = ALL

    def wait(self, _console):
        self.rec.order.append("wait_for_stores")
        if not self.wakes:
            raise errors.SetupError("EMB-31", "Qdrant/ArangoDB didn't come up.", "Look.")
        self.answers = True

    def wait_for_all(self, _console):
        self.rec.order.append("wait")
        self.answers = self.answers or self.wakes
        if not (self.answers or self.refuses):
            raise errors.SetupError("EMB-31", "Qdrant/ArangoDB didn't come up.", "Look.")

    def go(self, *argv, answer=""):
        return cli.main(
            list(argv),
            console=self.out,
            deps=self.deps,
            input_fn=lambda: answer,
            on_step=lambda *step: self.steps.append(step),
        )

    @property
    def updated(self):
        return "git_pull" in self.rec.order and "preflight" not in self.rec.order

    @property
    def said(self):
        return " ".join(self.out.file.getvalue().split())


@pytest.mark.parametrize(
    "how, before",
    [
        ({"answers": True}, ["state"]),
        ({}, ["state", "wait_for_stores", "state"]),
        ({"running": ""}, ["state", "compose", "wait_for_stores", "state"]),
        ({"running": "qdrant\n"}, ["state", "compose", "wait_for_stores", "state"]),
    ],
    ids=["stores answer", "still loading", "not up yet", "half up"],
)
def test_a_nightly_run_is_an_update_however_slowly_the_stores_start(tmp_path, how, before):
    night = Night(tmp_path, **how)
    assert night.go("--yes") == 0
    assert night.updated and night.rec.recorded_pull == [True]
    assert night.rec.order[: night.rec.order.index("git_head")] == before
    assert "claude" not in night.rec.order  # the MCP setup that an install does
    assert [step for step, *_ in night.steps][0] == "code"


@pytest.mark.parametrize("how", [{"answers": True}, {}, {"running": ""}])
def test_stores_that_were_read_and_are_empty_go_the_installs_way(tmp_path, how):
    night = Night(tmp_path, counts=(0, 0), **how)
    assert night.go("--yes") == 0
    assert "preflight" in night.rec.order and "git_pull" not in night.rec.order


@pytest.mark.parametrize("missing", ["cursor", ".env"])
def test_an_install_that_never_finished_goes_on(tmp_path, missing):
    night = Night(tmp_path, running="")
    (night.cursor if missing == "cursor" else night.repo / "consumer" / ".env").unlink()
    assert night.go("--yes") == 0
    assert "git_pull" not in night.rec.order and "wait_for_stores" not in night.rec.order


@pytest.mark.parametrize("running", [ALL, ""])
def test_stores_that_stay_silent_still_get_the_new_code(tmp_path, running):
    night = Night(tmp_path, running=running, wakes=False)
    assert night.go("--yes") == 1
    assert night.updated and "import" not in night.rec.order
    assert night.rec.recorded_pull == [] and "EMB-31" in night.said


def test_containers_that_dont_start_with_the_old_code_get_the_new(tmp_path):
    """New code may be what repairs them."""
    night = Night(tmp_path, running="")

    def start(_console):
        night.rec.order.append("compose")
        if "git_pull" not in night.rec.order:
            raise errors.SetupError("EMB-31", "docker compose up failed.", "Look.")
        night.answers = True

    night.deps["compose_up"] = start
    assert night.go("--yes") == 0 and night.updated
    assert "wait_for_stores" not in night.rec.order


@pytest.mark.parametrize("wakes", [True, False])
def test_the_log_says_why_the_run_waited(tmp_path, monkeypatch, wakes):
    noted = []
    monkeypatch.setattr(cli.runlog, "note", lambda _log, text, **_how: noted.append(text))
    night = Night(tmp_path, wakes=wakes)
    night.go("--yes")
    for said in (night.said, " ".join(noted)):
        assert "The databases don't answer yet" in said
        assert ("go on with the update for its new code" in said) is not wakes


def test_a_run_with_stores_that_answer_says_nothing_of_it(tmp_path):
    night = Night(tmp_path, answers=True)
    night.go("--yes")
    assert "don't answer yet" not in night.said


def test_a_store_that_refuses_our_password_has_answered(tmp_path):
    """Running containers that may be another copy's are left alone, as before."""
    night = Night(tmp_path, answers=True)
    night.refuses = True

    def refused(*_args, **_how):  # as the real one, which counts what is in the stores
        raise errors.SetupError("EMB-44", "ArangoDB refuses the password.", "Look.")

    night.deps["run_import"] = refused
    assert night.go("--yes") == 1
    assert "record_update" not in night.rec.order and night.rec.recorded_pull == []
    assert "compose" not in night.rec.order and "wait_for_stores" not in night.rec.order


def test_a_qdrant_that_loads_and_then_refuses_our_key_promises_no_new_code(tmp_path, monkeypatch):
    noted = []
    monkeypatch.setattr(cli.runlog, "note", lambda _log, text, **_how: noted.append(text))
    night = Night(tmp_path)

    def refused(_console):
        night.answers = True
        night.qdrant_refuses = True
        raise errors.SetupError("EMB-33", "Qdrant refuses the key.", "Look.")

    night.deps.update(wait_for_stores=refused, wait_for_services=refused)
    assert night.go("--yes") == 1
    assert "git_pull" not in night.rec.order and night.rec.recorded_pull == []
    for said in (night.said, " ".join(noted)):
        assert "EMB-33" in said and "new code" not in said


@pytest.mark.parametrize("found", [True, False], ids=["found", "gone"])
def test_a_docker_that_isnt_on_the_path_is_looked_for_first(tmp_path, found):
    """Docker Desktop that is off takes its command out of WSL2, and cron has a short PATH."""
    night, there = Night(tmp_path, answers=True), []
    docker = night.docker
    night.docker = lambda cmd, **how: docker(cmd) if there else RunResult(127, "", "not found")

    def ladder(*_args):
        night.rec.order.append("docker")
        if not found:
            raise errors.SetupError("EMB-20", "Docker isn't installed.", "Install it.")
        there.append(True)

    night.deps["ensure_docker"] = ladder
    night.answers = False
    assert night.go("--yes") == (0 if found else 1)
    assert night.updated is found and "preflight" not in night.rec.order
    assert found or ("EMB-20" in night.said and "compose" not in night.rec.order)


def test_another_copys_containers_are_never_started(tmp_path):
    def theirs():
        raise errors.SetupError("EMB-39", "They belong to another copy.", "Use that one.")

    night = Night(tmp_path, running="")
    night.deps["own_containers"] = theirs
    assert night.go("--yes") == 1 and "EMB-39" in night.said
    assert "compose" not in night.rec.order and "git_pull" not in night.rec.order


def test_nothing_is_started_beside_another_run(tmp_path, monkeypatch):
    from installer import background

    def busy(*_args):
        raise errors.SetupError("EMB-94", "An update is going on.", "Wait.")

    night = Night(tmp_path, running="")
    monkeypatch.setattr(background, "in_front", busy)
    assert night.go("--yes") == 1 and "compose" not in night.rec.order


def test_qdrants_new_key_is_told_when_the_wait_made_it(tmp_path):
    night, told = Night(tmp_path, running=""), []
    start = night.deps["compose_up"]
    night.deps["compose_up"] = lambda con: start(con) or not told
    night.deps["key_note_told"] = lambda: told.append(True)
    assert night.go("--yes") == 0
    assert told == [True] and night.said.count("Qdrant:") == 1


def test_stores_that_answer_while_compose_doesnt_are_an_install(tmp_path):
    night = Night(tmp_path, answers=True)
    night.docker = lambda cmd, **_how: RunResult(1 if "ps" in cmd else 0, "", "")
    assert night.go("--yes") == 0 and night.updated


def test_a_persons_run_is_asked_what_it_was_asked(tmp_path):
    night = Night(tmp_path)
    assert night.go() == 0  # the install's way, which waits for the services itself
    assert "wait_for_stores" not in night.rec.order and "preflight" in night.rec.order


def test_a_healthy_run_looks_once():
    rec = Recorder(state=replace(ALL_GOOD, stores_read=True))
    assert cli.main(["--yes"], console=console(), deps=make_deps(rec), input_fn=lambda: "") == 0
    assert rec.order.count("state") == 1


def test_the_stores_wait_ends_after_its_limit():
    from installer import stack

    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    def refused(_url):
        raise OSError("refused")

    how = {"sleep": sleep, "clock": lambda: now[0]}
    with pytest.raises(errors.SetupError) as raised:
        stack.wait_for_stores(console(), refused, **how)
    assert raised.value.code == "EMB-31" and 180 < now[0] < 200
    asked = []
    stack.wait_for_stores(console(), lambda url: asked.append(url) or (200, ""), **how)
    assert not any(":8100" in url for url in asked)  # the search model can take half an hour


def test_the_production_steps_can_wait_for_the_stores(tmp_path, monkeypatch):
    from installer import stack

    waited = []
    monkeypatch.setattr(stack, "wait_for_stores", lambda *_a, **_k: waited.append(True))
    deps = cli._production_deps(tmp_path, SimpleNamespace(yes=True), lambda *_a, **_k: None)
    deps["wait_for_stores"](console())
    assert waited == [True]


# --- how long a run waits for a container runtime that is still starting (issue 300) ------


def _docker_wait(
    tmp_path, monkeypatch, *argv, env=(), terminal=False, missing=None, releases=False
):
    """The seconds `cli.main` gives the runtime, through its real wiring; nothing is run."""
    night, seen = Night(tmp_path), {}
    if releases:  # such an install has no cursor file, and a migrate deletes it
        night.cursor.unlink()
        held = tmp_path / "state" / "releases" / "state.json"
        held.parent.mkdir()
        held.write_text("{}")
    if missing:
        (night.cursor if missing == "cursor" else night.repo / "consumer" / ".env").unlink()
    for name in ("CLAUDECODE", "EMBEDDINGTON_ACTOR", "EMBEDDINGTON_BANNER_SHOWN", "XDG_DATA_HOME"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {**night.env, **dict(env)}.items():
        monkeypatch.setenv(name, value)

    def ladder(*_args, **how):
        seen.update(how)
        raise errors.SetupError("EMB-21", "It didn't answer.", "Start it.")

    real = cli._production_deps

    def deps(*args, **how):
        bundle = real(*args, **how)
        off = replace(ALL_GOOD, docker_reachable=False, containers_running=False)
        bundle.update(detect_state=lambda _c: off)
        return bundle

    monkeypatch.setattr(cli, "_repo_root", lambda: night.repo)
    monkeypatch.setattr(cli, "_production_deps", deps)
    monkeypatch.setattr(cli, "_notice_if_stale", lambda *_a, **_k: None)
    monkeypatch.setattr(cli.runner, "run", lambda *_a, **_k: RunResult(1, "", ""))
    monkeypatch.setattr(cli.docker_ladder, "ensure_docker", ladder)
    monkeypatch.setattr("installer.engine.levels.is_interactive", lambda *_a: terminal)
    assert cli.main(list(argv), console=night.out, input_fn=lambda: "") == 1
    assert "EMB-21" in night.said
    return seen["wait_seconds"]


@pytest.mark.parametrize("releases", [False, True], ids=["one release", "releases"])
def test_the_nightly_run_gives_a_starting_runtime_ten_minutes(tmp_path, monkeypatch, releases):
    assert _docker_wait(tmp_path, monkeypatch, "--yes", releases=releases) == 600


@pytest.mark.parametrize("nightly, limit", [(True, 30), (False, None)])
def test_the_nightly_runs_first_look_at_docker_has_a_limit(tmp_path, monkeypatch, nightly, limit):
    """It comes before the wait, and a docker that hangs would hold the run there."""
    night, limits = Night(tmp_path), []

    def run(cmd, timeout=None, **_how):
        if cmd[:2] == ["docker", "info"]:
            limits.append(timeout)
            raise subprocess.TimeoutExpired(cmd, timeout)
        return RunResult(1, "", "")

    for name, value in {**night.env, "HOME": str(tmp_path)}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(cli.stack, "read_password", run)  # so that no store is asked
    args = cli._build_parser().parse_args(["--yes"])
    deps = cli._production_deps(night.repo, args, run, nobody_waits=nightly)
    st = deps["detect_state"](None)
    assert limits == [limit] and st.docker_present and not st.docker_reachable


@pytest.mark.parametrize(
    "argv, how",
    [
        (["--yes"], {"terminal": True}),
        (["--yes"], {"env": {"CLAUDECODE": "1"}}),
        (["--yes"], {"env": {"EMBEDDINGTON_ACTOR": "app"}}),
        (["--yes"], {"env": {"EMBEDDINGTON_BANNER_SHOWN": "1"}}),
        (["--yes"], {"missing": "cursor"}),
        (["--yes"], {"missing": ".env"}),
        (["--yes", "--update"], {}),
        (["--yes", "--start"], {}),
        (["--yes", "--repair"], {}),
        ([], {}),
    ],
    ids=["terminal", "Claude Code", "app", "install.sh", "no cursor", "no .env", "update", "start",
         "repair", "no --yes"],
)  # fmt: skip
def test_a_run_somebody_waits_for_keeps_two_minutes(tmp_path, monkeypatch, argv, how):
    assert _docker_wait(tmp_path, monkeypatch, *argv, **how) == 120
