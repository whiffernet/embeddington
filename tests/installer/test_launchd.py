"""launchd.py: the Mac's nightly agent. `launchctl` is always a fake and home is tmp_path."""

import os
import plistlib
import shlex
import stat
from functools import partial
from pathlib import Path

import pytest

from installer import launchd
from installer.errors import SetupError
from installer.runner import RunResult

OK = RunResult(0, "", "")
NO_DOCKER = {"which": lambda _: None, "env": {}}
UID = 501
DOMAIN = "gui/501"
TARGET = f"gui/501/{launchd.LABEL}"
BASE_PATH = "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"


class Launchctl:
    """A fake `run` that records commands and answers by the first two words.

    An answer is one RunResult, or a list used up one call at a time (then success).
    """

    def __init__(self, **answers):
        self.calls = []
        self.answers = answers

    def __call__(self, cmd, **_kw):
        self.calls.append(list(cmd))
        assert cmd[0] == "launchctl"
        answer = self.answers.get(cmd[1], OK)
        if isinstance(answer, list):
            return answer.pop(0) if answer else OK
        return answer

    def verbs(self):
        return [c[1] for c in self.calls if c[1] != "print"]


def no_sleep(_seconds):
    raise AssertionError("nothing to wait for")


def install(run, home, time="06:00", sleep=no_sleep, **kw):
    kw = {**NO_DOCKER, **kw}
    return launchd.install(run, "/opt/emb", time=time, home=home, uid=UID, sleep=sleep, **kw)


def refresh(run, home, **kw):
    kw = {**NO_DOCKER, **kw}
    return launchd.refresh(run, "/opt/emb", home=home, uid=UID, sleep=no_sleep, **kw)


def saved(home):
    return plistlib.loads(launchd.agent_path(home).read_bytes())


def put(home, data):
    path = launchd.agent_path(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_the_agent_runs_the_update_at_the_time(tmp_path):
    job = launchd.agent(
        tmp_path / "emb",
        time="07:05",
        which=lambda _: "/opt/homebrew/bin/docker",
        env={},
        home=tmp_path,
    )
    assert job["Label"] == "com.github.whiffernet.embeddington.update"
    assert job["StartCalendarInterval"] == {"Hour": 7, "Minute": 5}
    assert job["ProgramArguments"][:2] == ["/bin/sh", "-c"]
    assert job["ProgramArguments"][2] == (
        f"cd {tmp_path}/emb && set -a && . consumer/.env && set +a && "
        ".venv/bin/embeddington-setup --yes"
    )
    assert job["EnvironmentVariables"] == {"PATH": f"/opt/homebrew/bin:{BASE_PATH}"}
    assert (
        job["StandardOutPath"] == job["StandardErrorPath"] == f"{tmp_path}/embeddington-update.log"
    )
    assert "RunAtLoad" not in job


def test_without_docker_the_path_has_the_system_folders(tmp_path):
    job = launchd.agent("/opt/emb", home=tmp_path, **NO_DOCKER)
    assert job["EnvironmentVariables"] == {"PATH": BASE_PATH}
    assert job["StartCalendarInterval"] == {"Hour": 6, "Minute": 0}


def test_an_awkward_clone_path_stays_one_path(tmp_path):
    root = '/Users/x/My "Files" & 100%'
    job = plistlib.loads(plistlib.dumps(launchd.agent(root, home=tmp_path, **NO_DOCKER)))
    assert shlex.split(job["ProgramArguments"][2])[:3] == ["cd", root, "&&"]


def test_a_custom_state_folder_stands_right_before_the_command(tmp_path):
    job = launchd.agent(
        "/opt/emb", which=lambda _: None, env={"EMBEDDINGTON_HOME": "/data/my emb"}, home=tmp_path
    )
    assert job["ProgramArguments"][2].endswith(
        "set +a && EMBEDDINGTON_HOME='/data/my emb' .venv/bin/embeddington-setup --yes"
    )


def test_no_secret_reaches_the_file(tmp_path):
    clone = tmp_path / "emb"
    (clone / "consumer").mkdir(parents=True)
    (clone / "consumer/.env").write_text("ARANGO_ROOT_PASSWORD=CANARY\nQDRANT_API_KEY=CANARY\n")
    launchd.install(
        Launchctl(),
        clone,
        time="06:00",
        which=lambda _: None,
        env={"ARANGO_ROOT_PASSWORD": "CANARY"},
        home=tmp_path,
        uid=UID,
    )
    assert b"CANARY" not in launchd.agent_path(tmp_path).read_bytes()


def test_install_enables_boots_out_and_bootstraps(tmp_path):
    run = Launchctl(bootout=RunResult(3, "", "Boot-out failed: 3: No such process"))
    assert install(run, tmp_path, time="7:05") == "installed"
    path = tmp_path / "Library/LaunchAgents/com.github.whiffernet.embeddington.update.plist"
    assert [c for c in run.calls if c[1] != "print"] == [
        ["launchctl", "enable", TARGET],
        ["launchctl", "bootout", TARGET],
        ["launchctl", "bootstrap", DOMAIN, str(path)],
    ]
    assert ["launchctl", "print", DOMAIN] in run.calls
    assert saved(tmp_path)["StartCalendarInterval"] == {"Hour": 7, "Minute": 5}
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert list(path.parent.iterdir()) == [path]


def test_uid_defaults_to_this_user(tmp_path):
    run = Launchctl()
    launchd.install(run, "/opt/emb", time="06:00", home=tmp_path, **NO_DOCKER)
    assert ["launchctl", "print", f"gui/{os.getuid()}"] in run.calls


def test_a_bootstrap_still_in_progress_is_tried_again(tmp_path):
    busy = RunResult(37, "", "Bootstrap failed: 37: Operation already in progress")
    run = Launchctl(bootstrap=[busy] * 5)
    waits = []
    assert install(run, tmp_path, sleep=waits.append) == "installed"
    assert run.verbs().count("bootstrap") == 6
    assert waits == [1] * 5


def test_a_bootstrap_that_stays_busy_fails(tmp_path):
    run = Launchctl(bootstrap=RunResult(37, "", "Operation already in progress"))
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path, sleep=lambda _: None)
    assert raised.value.code == "EMB-62"
    assert run.verbs().count("bootstrap") == 6


def test_without_a_desktop_login_the_file_waits_for_the_next_one(tmp_path):
    run = Launchctl(print=RunResult(125, "", "Domain does not support specified action"))
    assert install(run, tmp_path) == "installed-next-login"
    assert launchd.present(tmp_path)
    assert "bootout" not in run.verbs() and "bootstrap" not in run.verbs()


@pytest.mark.parametrize("rc", [5, 125])
def test_a_failed_bootstrap_removes_the_new_file(tmp_path, rc):
    said = f"Bootstrap failed: {rc}: https://me:CANARY@example.com/x"
    run = Launchctl(bootstrap=RunResult(rc, "", said))
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path)
    error = raised.value
    assert error.code == "EMB-62"
    assert error.evidence.exit_code == rc
    assert f"Bootstrap failed: {rc}" in error.evidence.output_tail
    assert "CANARY" not in error.evidence.output_tail + error.friendly
    assert not launchd.agent_path(tmp_path).exists()


def test_a_failed_bootstrap_puts_the_old_file_back(tmp_path):
    install(Launchctl(), tmp_path)
    old = launchd.agent_path(tmp_path).read_bytes()
    run = Launchctl(bootstrap=RunResult(5, "", "Input/output error"))
    with pytest.raises(SetupError):
        install(run, tmp_path, time="09:00")
    assert launchd.agent_path(tmp_path).read_bytes() == old


def test_a_missing_launchctl_is_a_failure(tmp_path):
    missing = RunResult(127, "", "command not found: launchctl")
    run = Launchctl(enable=missing, print=missing, bootout=missing, bootstrap=missing)
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path)
    assert raised.value.code == "EMB-62"
    assert "command not found: launchctl" in raised.value.friendly
    assert not launchd.agent_path(tmp_path).exists()


def test_a_folder_that_cannot_be_written_is_a_failure(tmp_path):
    (tmp_path / "Library").write_text("a file where the folder should be")
    run = Launchctl()
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path)
    assert raised.value.code == "EMB-62"
    assert run.calls == []


@pytest.mark.parametrize(
    "data",
    [
        None,
        b"not a plist",
        plistlib.dumps({"Label": "com.example.other"}),
        plistlib.dumps(["a", "list"]),
    ],
)
def test_only_our_own_readable_file_counts(tmp_path, data):
    if data is not None:
        put(tmp_path, data)
    assert launchd.present(tmp_path) is False
    assert launchd.installed_time(tmp_path) is None


def test_installed_time_reads_hour_and_minute(tmp_path):
    install(Launchctl(), tmp_path, time="07:05")
    assert launchd.present(tmp_path) is True
    assert launchd.installed_time(tmp_path) == "07:05"


@pytest.mark.parametrize(
    "when",
    [
        [{"Hour": 6, "Minute": 0}, {"Hour": 18, "Minute": 0}],
        {"Hour": 6},
        {"Hour": 25, "Minute": 0},
        {"Hour": "6", "Minute": 0},
    ],
)
def test_installed_time_is_none_for_anything_but_one_time(tmp_path, when):
    put(tmp_path, plistlib.dumps({"Label": launchd.LABEL, "StartCalendarInterval": when}))
    assert launchd.installed_time(tmp_path) is None


def test_remove_boots_out_and_deletes_the_file(tmp_path):
    install(Launchctl(), tmp_path)
    run = Launchctl()
    assert launchd.remove(run, home=tmp_path, uid=UID) == "removed"
    assert run.calls == [["launchctl", "bootout", TARGET]]
    assert not launchd.agent_path(tmp_path).exists()


@pytest.mark.parametrize("asked", [113, 127])
def test_remove_deletes_the_file_of_a_job_that_was_not_loaded(tmp_path, asked):
    install(Launchctl(), tmp_path)
    run = Launchctl(bootout=RunResult(3, "", "No such process"), print=RunResult(asked, "", ""))
    assert launchd.remove(run, home=tmp_path, uid=UID) == "removed"
    assert run.calls == [["launchctl", "bootout", TARGET], ["launchctl", "print", TARGET]]
    assert not launchd.agent_path(tmp_path).exists()


def test_remove_keeps_the_file_of_a_job_that_stays_loaded(tmp_path):
    install(Launchctl(), tmp_path)
    run = Launchctl(bootout=RunResult(5, "", "Input/output error"))
    waits = []
    with pytest.raises(SetupError) as raised:
        launchd.remove(run, home=tmp_path, uid=UID, sleep=waits.append)
    error = raised.value
    assert error.code == "EMB-62"
    assert "macOS still runs the nightly update" in error.friendly
    assert str(launchd.agent_path(tmp_path)) in error.friendly
    path = launchd.agent_path(tmp_path)
    assert error.fix == f"Run `launchctl bootout {TARGET}`, then delete {path}."
    assert error.fix_command == f"launchctl bootout {TARGET}"
    assert error.evidence.exit_code == 5
    assert launchd.present(tmp_path)
    assert run.calls.count(["launchctl", "print", TARGET]) == 5
    assert waits == [1] * 4


def test_remove_waits_for_a_job_that_is_just_ending(tmp_path):
    install(Launchctl(), tmp_path)
    busy = RunResult(37, "", "Operation already in progress")
    run = Launchctl(bootout=busy, print=[OK, OK, RunResult(113, "", "")])
    waits = []
    assert launchd.remove(run, home=tmp_path, uid=UID, sleep=waits.append) == "removed"
    assert waits == [1, 1]
    assert not launchd.agent_path(tmp_path).exists()


def test_remove_without_our_file_touches_nothing(tmp_path):
    run = Launchctl()
    assert launchd.remove(run, home=tmp_path, uid=UID) == "absent"
    other = put(tmp_path, plistlib.dumps({"Label": "com.example.other"}))
    assert launchd.remove(run, home=tmp_path, uid=UID) == "absent"
    assert run.calls == [] and other.exists()


def test_remove_without_launchctl_keeps_the_file(tmp_path):
    install(Launchctl(), tmp_path)
    run = Launchctl(bootout=RunResult(127, "", "command not found: launchctl"))
    with pytest.raises(SetupError) as raised:
        launchd.remove(run, home=tmp_path, uid=UID)
    assert raised.value.code == "EMB-62"
    path = launchd.agent_path(tmp_path)
    assert str(path) in raised.value.friendly
    assert "the launchd agent wasn't changed" in raised.value.friendly
    assert raised.value.fix == f"Delete {path} yourself, then log out of the Mac and in again."
    assert launchd.present(tmp_path)


def test_remove_says_the_update_is_stopped_when_the_file_stays(tmp_path, monkeypatch):
    install(Launchctl(), tmp_path)

    def refuse(self, missing_ok=False):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(SetupError) as raised:
        launchd.remove(Launchctl(), home=tmp_path, uid=UID)
    error = raised.value
    path = str(launchd.agent_path(tmp_path))
    assert error.code == "EMB-62"
    assert error.friendly.startswith("The launchd agent is stopped, but ")
    assert "macOS loads it again at the next login" in error.friendly
    assert path in error.friendly and path in error.fix
    assert "wasn't changed" not in error.friendly


def test_refresh_keeps_the_time(tmp_path):
    install(Launchctl(), tmp_path, time="07:30")
    run = Launchctl()
    assert refresh(run, tmp_path, which=lambda _: "/opt/homebrew/bin/docker") == "refreshed"
    assert saved(tmp_path)["StartCalendarInterval"] == {"Hour": 7, "Minute": 30}
    assert saved(tmp_path)["EnvironmentVariables"]["PATH"].startswith("/opt/homebrew/bin:")
    assert run.verbs() == ["enable", "bootout", "bootstrap"]


def test_refresh_with_a_time_changes_it(tmp_path):
    install(Launchctl(), tmp_path)
    assert refresh(Launchctl(), tmp_path, time="09:15") == "refreshed"
    assert launchd.installed_time(tmp_path) == "09:15"


def test_refresh_of_the_same_file_runs_nothing(tmp_path):
    install(Launchctl(), tmp_path, time="07:30")
    run = Launchctl()
    assert refresh(run, tmp_path) == "unchanged"
    assert run.calls == []


def test_refresh_without_an_agent_creates_none(tmp_path):
    run = Launchctl()
    assert refresh(run, tmp_path) == "absent"
    assert run.calls == [] and not launchd.agent_path(tmp_path).exists()


def test_refresh_without_a_desktop_login_still_counts(tmp_path):
    install(Launchctl(), tmp_path)
    run = Launchctl(print=RunResult(125, "", ""))
    assert refresh(run, tmp_path, time="09:15") == "refreshed"


def test_refresh_from_the_agent_itself_never_calls_launchctl(tmp_path):
    install(Launchctl(), tmp_path)
    run = Launchctl()
    env = {"XPC_SERVICE_NAME": launchd.LABEL}
    assert refresh(run, tmp_path, env=env, time="09:15") == "refreshed"
    assert run.calls == []
    assert launchd.installed_time(tmp_path) == "09:15"


def test_refresh_under_another_xpc_name_reloads_the_agent(tmp_path):
    """A Terminal window on a Mac has XPC_SERVICE_NAME=0."""
    install(Launchctl(), tmp_path)
    run = Launchctl()
    env = {"XPC_SERVICE_NAME": "0"}
    assert refresh(run, tmp_path, env=env, time="09:15") == "refreshed"
    assert run.verbs() == ["enable", "bootout", "bootstrap"]


@pytest.mark.parametrize("broken", ["enable", "bootstrap"])
@pytest.mark.parametrize(
    "change, again",
    [
        (install, "embeddington settings set updates.enabled on"),
        (
            partial(refresh, strict=True, time="09:15"),
            "embeddington settings set updates.time 09:15",
        ),
        (partial(refresh, strict=True, env={"EMBEDDINGTON_HOME": "/new"}), "embeddington update"),
    ],
    ids=["turned on", "new time", "renewed"],
)
def test_a_failed_load_names_the_command_to_run_again(tmp_path, change, again, broken):
    if change is not install:
        install(Launchctl(), tmp_path)
    rc = 127 if broken == "enable" else 5
    with pytest.raises(SetupError) as raised:
        change(Launchctl(**{broken: RunResult(rc, "", "no")}), tmp_path)
    assert raised.value.fix == (
        f"Run `{again}` from a Terminal window on the Mac's desktop. If it still fails, "
        "`launchctl`'s message above says why."
    )
    assert raised.value.fix_command == again


def test_a_failed_refresh_raises_only_when_strict(tmp_path):
    install(Launchctl(), tmp_path)
    broken = RunResult(5, "", "Input/output error")
    assert refresh(Launchctl(bootstrap=broken), tmp_path, time="09:15") == "failed"
    with pytest.raises(SetupError) as raised:
        refresh(Launchctl(bootstrap=broken), tmp_path, time="09:15", strict=True)
    assert raised.value.code == "EMB-62"
    assert launchd.installed_time(tmp_path) == "06:00"


class ReadsTheFile(Launchctl):
    """A Launchctl that also keeps what the agent's file held at each `bootstrap`."""

    def __init__(self, home, **answers):
        super().__init__(**answers)
        self.home, self.loaded = home, []

    def __call__(self, cmd, **kw):
        if cmd[1] == "bootstrap":
            self.loaded.append(launchd.agent_path(self.home).read_bytes())
        return super().__call__(cmd, **kw)


def test_a_failed_change_loads_the_old_agent_again(tmp_path):
    install(Launchctl(), tmp_path)
    old = launchd.agent_path(tmp_path).read_bytes()
    run = ReadsTheFile(tmp_path, bootstrap=[RunResult(5, "", "Input/output error")])
    with pytest.raises(SetupError):
        install(run, tmp_path, time="09:00")
    assert launchd.agent_path(tmp_path).read_bytes() == old
    assert run.calls[-1] == ["launchctl", "bootstrap", DOMAIN, str(launchd.agent_path(tmp_path))]
    assert len(run.loaded) == 2 and run.loaded[0] != old and run.loaded[-1] == old


def test_a_failed_reload_of_the_old_agent_keeps_the_first_error(tmp_path):
    install(Launchctl(), tmp_path)
    run = Launchctl(
        bootstrap=[RunResult(5, "", "first failure"), RunResult(125, "", "second failure")]
    )
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path, time="09:00")
    assert run.verbs().count("bootstrap") == 2
    assert raised.value.evidence.exit_code == 5
    assert raised.value.evidence.output_tail == "first failure"
    said = raised.value.friendly
    assert "first failure" in said
    assert "the launchd agent is off until the next login on the Mac's desktop" in said
    assert "macOS loads the old schedule again" in said
    assert "nightly update is off" not in said
    assert "wasn't changed" not in said


def test_a_reload_that_works_means_nothing_changed(tmp_path):
    install(Launchctl(), tmp_path)
    run = Launchctl(bootstrap=[RunResult(5, "", "Input/output error")])
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path, time="09:00")
    assert "wasn't changed" in raised.value.friendly


def test_a_reload_still_in_progress_is_tried_again(tmp_path):
    install(Launchctl(), tmp_path)
    busy = RunResult(37, "", "Operation already in progress")
    run = Launchctl(bootstrap=[RunResult(5, "", "Input/output error"), busy])
    waits = []
    with pytest.raises(SetupError) as raised:
        install(run, tmp_path, time="09:00", sleep=waits.append)
    assert waits == [1]
    assert run.verbs().count("bootstrap") == 3
    assert "wasn't changed" in raised.value.friendly


def writes_only_once(monkeypatch):
    """Let the new file be written, then refuse every later write."""
    real, done = launchd._write, []

    def write(path, data):
        if done:
            raise PermissionError(13, "Permission denied", str(path))
        done.append(path)
        real(path, data)

    monkeypatch.setattr(launchd, "_write", write)


def left_behind(run, home, **kw):
    """The EMB-62 of a failed install, checked for what every left-behind file needs."""
    with pytest.raises(SetupError) as raised:
        install(run, home, **kw)
    error = raised.value
    said = error.friendly
    assert error.code == "EMB-62"
    assert "wasn't changed" not in said
    assert f"the new file {launchd.agent_path(home)} couldn't be taken back" in said
    assert "loads the new schedule" in said
    assert error.evidence.output_tail == "first failure"
    return said


def test_an_old_file_that_cannot_be_written_back_is_named(tmp_path, monkeypatch):
    install(Launchctl(), tmp_path)
    writes_only_once(monkeypatch)
    run = Launchctl(bootstrap=RunResult(5, "", "first failure"))
    said = left_behind(run, tmp_path, time="09:00")
    assert "the launchd agent is off until the next login on the Mac's desktop" in said
    assert run.verbs().count("bootstrap") == 1
    assert launchd.installed_time(tmp_path) == "09:00"


def test_a_new_file_that_cannot_be_removed_is_named(tmp_path, monkeypatch):
    def refuse(self, missing_ok=False):
        raise PermissionError(13, "Permission denied", str(self))

    monkeypatch.setattr(Path, "unlink", refuse)
    said = left_behind(Launchctl(bootstrap=RunResult(5, "", "first failure")), tmp_path)
    assert "the launchd agent is off until the next login on the Mac's desktop" in said


def test_a_file_left_before_bootout_does_not_claim_the_update_is_off(tmp_path, monkeypatch):
    install(Launchctl(), tmp_path)
    writes_only_once(monkeypatch)
    said = left_behind(
        Launchctl(enable=RunResult(127, "", "first failure")), tmp_path, time="09:00"
    )
    assert "is off" not in said
    assert "at the next login" in said


def test_a_failed_first_install_loads_nothing_again(tmp_path):
    run = Launchctl(bootstrap=RunResult(5, "", "Input/output error"))
    with pytest.raises(SetupError):
        install(run, tmp_path)
    assert run.verbs().count("bootstrap") == 1
    assert not launchd.agent_path(tmp_path).exists()


def test_a_file_that_was_not_ours_is_put_back_and_not_loaded(tmp_path):
    other = plistlib.dumps({"Label": "com.example.other"})
    path = put(tmp_path, other)
    run = Launchctl(bootstrap=RunResult(5, "", "Input/output error"))
    with pytest.raises(SetupError):
        install(run, tmp_path)
    assert run.verbs().count("bootstrap") == 1
    assert path.read_bytes() == other


@pytest.mark.parametrize("rc, there", [(0, True), (125, False), (127, False)])
def test_the_desktop_login_is_read_from_the_exit_code_alone(rc, there):
    run = Launchctl(print=RunResult(rc, "state = not an interface", "no"))
    assert launchd.desktop_login(run, uid=UID) is there
    assert run.calls == [["launchctl", "print", DOMAIN]]


@pytest.mark.parametrize("how", ["launchctl", "file"])
def test_a_change_that_didnt_happen_speaks_of_the_agent_alone(tmp_path, how):
    if how == "file":
        (tmp_path / "Library").write_text("a file where the folder should be")
    with pytest.raises(SetupError) as raised:
        install(Launchctl(bootstrap=RunResult(5, "", "Input/output error")), tmp_path)
    assert "so the launchd agent wasn't changed." in raised.value.friendly
    assert "nightly schedule" not in raised.value.friendly
