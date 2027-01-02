"""windows_side.py: what WSL2 asks Windows about. PowerShell is always a fake."""

import base64
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

from installer import schedule, windows_side, windows_task
from installer.runner import RunResult, TimeoutExpired
from installer.windows_side import (
    Facts,
    Place,
    Seen,
    disk_usage,
    drive_free,
    is_windows_program,
    look,
    to_linux,
)
from tests.installer.test_windows_task import (
    ENV,
    REFUSED,
    Windows,
    linux_user,  # noqa: F401 (an autouse fixture)
)

GB = 10**9
ANNA = r"C:\Users\Anna"


def _b64(text):
    return base64.b64encode(text.encode()).decode()


def windows(*, drive_free=50 * GB, **facts):
    """A `Windows` that answers both scripts, by default for a PC without any Claude.

    A list gives one line for each of its values, and None gives no line.
    """
    said = {
        "profile": ANNA,
        "roaming": rf"{ANNA}\AppData\Roaming",
        "local": rf"{ANNA}\AppData\Local",
        **facts,
    }
    played = Windows()
    if drive_free is not None:
        played.drive = f"emb-drive_free {_b64(str(drive_free))}\r\n"
    for name, value in said.items():
        for one in value if isinstance(value, list) else [value]:
            if one is not None:
                played.facts += f"emb-{name} {_b64(str(one))}\r\n"
    return played


def small_drive(monkeypatch, free=2 * 2**30):
    """A WSL2 with 900 GB free on its own disk and ``free`` on Windows' drive. Gives its `run`."""
    here = type(shutil.disk_usage("/"))(1000 * 2**30, 100 * 2**30, 900 * 2**30)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: here)
    return windows(drive_free=free)


class Raises:
    """A `run` that only raises ``error``."""

    def __init__(self, error):
        self.error, self.calls = error, 0

    def __call__(self, cmd, **how):
        self.calls += 1
        raise self.error


@pytest.fixture
def hangs():
    return Raises(TimeoutExpired("powershell.exe", 30))


@pytest.fixture
def now(monkeypatch):
    """The clock, as a list with one number."""
    time = [100.0]
    monkeypatch.setattr(windows_side.time, "monotonic", lambda: time[0])
    return time


def no_sleep(_seconds):
    raise AssertionError("nothing to wait for")


# --- look ----------------------------------------------------------------------------------


def test_names_with_accents_and_quotes_arrive_unchanged():
    seen = look(windows(profile="C:\\Users\\José O'Neil"), platform="wsl2", env=ENV)
    assert seen.state == "there" and seen.facts.profile == "C:\\Users\\José O'Neil"


def test_a_pc_with_every_claude():
    desktop = [rf"{ANNA}\AppData\Roaming\Claude", r"C:\P\Claude_x\LocalCache\Roaming\Claude"]
    run = windows(claude=r"C:\b\claude.exe", claude_config=r"D:\my conf", desktop_dirs=desktop)
    assert look(run, platform="wsl2", env=ENV, sleep=no_sleep) == Seen(
        "there",
        Facts(
            profile=ANNA,
            roaming=rf"{ANNA}\AppData\Roaming",
            local=rf"{ANNA}\AppData\Local",
            claude=r"C:\b\claude.exe",
            claude_script=None,
            claude_config=r"D:\my conf",
            desktop_dirs=tuple(desktop),
        ),
        Place("Ubuntu-24.04", "tester"),
    )


def test_what_isnt_there_is_none():
    facts = look(windows(), platform="wsl2", env=ENV).facts
    assert facts.claude is facts.claude_script is facts.claude_config is None
    assert facts.desktop_dirs == facts.desktop_unseen == ()


def test_a_folder_that_wasnt_looked_into_is_named():
    """Otherwise Claude Desktop would read as not installed."""
    server = [r"\\server\anna\Claude", r"H:\Local\Packages"]
    facts = look(windows(desktop_unseen=server), platform="wsl2", env=ENV).facts
    assert facts.desktop_dirs == () and facts.desktop_unseen == tuple(server)


def test_silence_is_unknown(hangs):
    assert look(hangs, platform="wsl2", env=ENV) == Seen("unknown", None, None)


@pytest.mark.parametrize(
    "answer",
    [
        Windows.failed(REFUSED),
        Windows.ok(),
        Windows.ok(lines="emb-profile n0t-base64\r\n"),
        Windows.ok(lines=f"emb-profile {_b64(ANNA)}\r\n"),
        RunResult(0, "", ""),
        OSError(11, "Resource temporarily unavailable"),
    ],
    ids=["failed", "no facts", "garbled", "half of it", "silent", "no more processes"],
)
def test_an_answer_that_says_too_little_is_unknown(answer):
    run = Windows(answer=answer)
    assert look(run, platform="wsl2", env=ENV) == Seen("unknown", None, None)


@pytest.mark.parametrize("failure", [OSError(8, "Exec format error"), PermissionError(13, "no")])
def test_where_linux_cannot_start_windows_programs(failure):
    assert look(Raises(failure), platform="wsl2", env=ENV).state == "no-windows"


def test_a_brief_fault_is_asked_about_once_more():
    run, waits = windows(), []
    run.answer = [RunResult(1, "", "WSL ERROR: accept4 failed 110")]
    assert look(run, platform="wsl2", env=ENV, sleep=waits.append).state == "there"
    assert waits == [windows_side._PAUSE_SECONDS]


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_nothing_is_asked_off_wsl2(platform):
    must_not_run = Raises(AssertionError("asked"))
    assert look(must_not_run, platform=platform, env=ENV) == Seen("not-wsl2", None, None)


def test_every_question_has_the_limit_of_a_look():
    """cron gives no WSL_DISTRO_NAME, so `wslpath` is asked first."""
    run, limits = windows(), []
    run.wslpath = RunResult(0, "\\\\wsl.localhost\\Debian\\\n", "")

    def asked(cmd, **how):
        limits.append((cmd[0].rpartition("/")[2], how["timeout"], how["own_session"]))
        return run(cmd, **how)

    assert look(asked, platform="wsl2", env={}).place == Place("Debian", "tester")
    assert limits == [("wslpath", 30, True), ("powershell.exe", 30, True)]


# --- what is remembered --------------------------------------------------------------------


def test_an_answer_is_kept_for_a_moment(now):
    run = windows()
    first = look(run, platform="wsl2", env=ENV)
    now[0] += 4.9
    assert look(run, platform="wsl2", env=ENV) == first and len(run.calls) == 1
    now[0] += 0.2
    look(run, platform="wsl2", env=ENV)
    assert len(run.calls) == 2
    windows_side.forget()
    look(run, platform="wsl2", env=ENV)
    assert len(run.calls) == 3


def test_a_hanging_windows_is_waited_for_once(hangs, now):
    for _ in range(2):
        assert look(hangs, platform="wsl2", env=ENV).state == "unknown"
    now[0] += 59
    with pytest.raises(TimeoutExpired):
        windows_task.look(hangs, env=ENV)
    assert windows_task.time_when_off(hangs, env=ENV) is None
    assert hangs.calls == 1
    now[0] += 2
    assert look(hangs, platform="wsl2", env=ENV).state == "unknown"
    assert hangs.calls == 2


class AtOnce:
    """Several threads that look at the same Windows, whose first answers wait until they may come.

    Attributes:
        run: What they look with. ``answers`` has one callable for each time it is called.
        calls: How often it was called.
        found: What each look came to, by its thread's number.
    """

    def __init__(self, monkeypatch, *answers):
        self.answers, self.calls, self.found, self.threads = list(answers), 0, {}, []
        self._there, self._changed = set(), threading.Condition()
        lock = getattr(windows_side, "_asking", threading.RLock())
        outer = self

        class Counted:
            """The real lock. Whoever comes to it is counted."""

            def __enter__(self):
                outer.arrived()
                lock.acquire()

            def __exit__(self, *_error):
                lock.release()

        monkeypatch.setattr(windows_side, "_asking", Counted(), raising=False)

    def arrived(self):
        with self._changed:
            self._there.add(threading.get_ident())
            self._changed.notify_all()

    def run(self, cmd, **how):
        self.calls += 1
        answer = self.answers.pop(0)
        self.arrived()
        return answer(cmd, **how)

    def start(self, count=1):
        """Start so many looks, and wait until each is asking or waits for one that is."""
        for number in range(len(self.threads), len(self.threads) + count):
            self.threads.append(threading.Thread(target=self._look, args=(number,), daemon=True))
            self.threads[-1].start()
        with self._changed:
            assert self._changed.wait_for(lambda: len(self._there) == len(self.threads), 10)

    def _look(self, number):
        self.found[number] = look(self.run, platform="wsl2", env=ENV, sleep=no_sleep)

    def end(self):
        for thread in self.threads:
            thread.join(10)
        assert sorted(self.found) == list(range(len(self.threads)))  # none hangs, none raised
        return [self.found[number] for number in range(len(self.threads))]


def after(event, answer):
    """``answer``, a `run`, once ``event`` is set."""

    def run(cmd, **how):
        assert event.wait(10)
        return answer(cmd, **how)

    return run


def test_looks_at_the_same_moment_share_one_answer(monkeypatch):
    go = threading.Event()
    looks = AtOnce(monkeypatch, *[after(go, windows())] * 5)
    looks.start(5)
    go.set()
    first, *others = looks.end()
    assert first.state == "there" and all(seen == first for seen in others)
    assert looks.calls == 1


def test_looks_at_the_same_moment_share_the_silence(monkeypatch, hangs):
    go = threading.Event()
    looks = AtOnce(monkeypatch, *[after(go, hangs)] * 5)
    looks.start(5)
    go.set()
    assert [seen.state for seen in looks.end()] == ["unknown"] * 5
    assert looks.calls == 1


def test_forgetting_during_a_look_lets_nobody_take_its_answer(monkeypatch):
    """Neither who comes afterwards, who doesn't wait for it either, nor who waited already."""
    go = threading.Event()
    looks = AtOnce(monkeypatch, after(go, windows(local="1")), windows(local="2"))
    looks.start(2)
    windows_side.forget()
    looks.start(1)
    looks.threads[2].join(10)
    assert looks.found[2].facts.local == "2" and len(looks.found) == 1
    go.set()
    found = sorted(seen.facts.local for seen in looks.end())
    assert found == ["1", "2", "2"] and looks.calls == 2


def test_a_look_from_inside_a_look_does_not_wait_for_itself(monkeypatch):
    answer, inner = windows(), []

    def asks_too(cmd, **how):
        inner.append(look(looks.run, platform="wsl2", env=ENV))
        return answer(cmd, **how)

    looks = AtOnce(monkeypatch, asks_too, answer)
    looks.start()
    assert looks.end()[0].state == "there" and inner[0].state == "there"


class Slow:
    """A PowerShell that needs ``seconds`` for each answer; ``limits`` are those it was given."""

    def __init__(self, seconds):
        self.windows, self.seconds, self.limits = windows(), seconds, []

    def __call__(self, cmd, **how):
        if cmd[0] == "crontab":
            return RunResult(1, "", "no crontab for tester")
        self.limits.append(how["timeout"])
        if how["timeout"] < self.seconds:
            raise TimeoutExpired(cmd, how["timeout"])
        return self.windows(cmd, **how)


REFRESH = {"env": ENV, "which": lambda _: None}


@pytest.mark.parametrize("time", [None, "05:00"], ids=["an update", "a new time"])
def test_a_slow_windows_still_gets_the_longer_limit_after_a_look(tmp_path, time):
    run = Slow(40)
    windows_task.install(run, "/old/emb", time="06:00", home=tmp_path, **REFRESH)
    run.limits.clear()
    with pytest.raises(TimeoutExpired):
        windows_task.look(run, env=ENV)
    how = {"time": time, "home": tmp_path, **REFRESH}
    assert windows_task.refresh(run, "/opt/emb", **how) == "refreshed"
    assert run.limits == [30, 120, 120]


def test_a_new_time_reaches_a_slow_windows(tmp_path):
    run = Slow(40)
    where = {"home": tmp_path, **REFRESH}
    windows_task.install(run, "/opt/emb", time="06:00", **where)
    assert schedule.set_time(run, "/opt/emb", "05:00", platform="wsl2", **where) == "refreshed"
    assert "T05:00:00" in next(iter(run.windows.tasks.values()))


def test_a_windows_that_always_hangs_is_waited_for_once_per_limit(tmp_path):
    run = Slow(float("inf"))
    for _ in range(3):
        assert look(run, platform="wsl2", env=ENV).state == "unknown"
        for time in (None, "05:00"):
            how = {"time": time, "home": tmp_path, **REFRESH}
            assert windows_task.refresh(run, "/opt/emb", **how) == "failed"
        with pytest.raises(TimeoutExpired):
            windows_task.look(run, env=ENV)
    assert run.limits == [30, 120]


def test_a_short_wait_that_ends_late_doesnt_shorten_what_is_remembered(hangs):
    """A look in another thread can run out after a longer question did."""
    who = Place("Ubuntu-24.04", "tester")
    for seconds in (120, 30):
        with pytest.raises(TimeoutExpired):
            windows_side.ask_once(hangs, "$r=''", who=who, timeout=seconds)
    with pytest.raises(TimeoutExpired):
        windows_side.dont_wait_again(timeout=120)
    assert windows_side.silence(timeout=120).cmd == "powershell.exe"
    windows_side.dont_wait_again(timeout=121)
    windows_side.dont_wait_again()  # no limit is the longest
    assert windows_side.silence(timeout=121) is windows_side.silence() is None


def test_a_task_that_hangs_isnt_waited_for_again_by_a_look(hangs):
    with pytest.raises(TimeoutExpired):
        windows_task.look(hangs, env=ENV)
    assert look(hangs, platform="wsl2", env=ENV).state == "unknown"
    assert hangs.calls == 1


def test_another_way_to_run_it_doesnt_wait_again(hangs):
    """Each part of the app runs programs through a function of its own."""
    look(hangs, platform="wsl2", env=ENV)
    other = windows()
    assert look(other, platform="wsl2", env=ENV).state == "unknown" and other.calls == []


def test_without_a_name_a_hanging_wslpath_is_waited_for_once(hangs):
    for _ in range(2):
        assert look(hangs, platform="wsl2", env={}).state == "unknown"
    assert hangs.calls == 1


def test_the_tasks_name_is_still_told_when_powershell_hangs():
    """`wslpath` can answer though PowerShell doesn't, and an uninstall names the task."""
    run = Windows(answer=TimeoutExpired("powershell.exe", 30))
    run.wslpath = RunResult(0, "\\\\wsl$\\Debian\\\n", "")
    assert look(run, platform="wsl2", env={}).state == "unknown"
    assert windows_task.ending(run, env={}) == "Debian - tester"


def test_a_change_asks_all_the_same_and_its_answer_counts(hangs, tmp_path):
    look(hangs, platform="wsl2", env=ENV)
    run = windows()
    how = {"env": ENV, "home": tmp_path, "which": lambda _: None}
    assert windows_task.install(run, "/opt/emb", time="06:00", **how) == "installed"
    assert look(run, platform="wsl2", env=ENV).state == "there"


def test_a_change_that_ran_out_of_time_isnt_followed_by_another_wait(hangs):
    with pytest.raises(windows_task.SetupError):
        windows_task.remove(hangs, env=ENV)
    assert look(hangs, platform="wsl2", env=ENV).state == "unknown"
    assert hangs.calls == 1


def test_a_look_that_was_under_way_when_all_was_forgotten_isnt_kept():
    """The app looks in one thread while another one changes something."""
    run = windows()

    def slow(cmd, **how):
        windows_side.forget()
        return run(cmd, **how)

    look(slow, platform="wsl2", env=ENV)
    look(slow, platform="wsl2", env=ENV)
    assert len(run.calls) == 2


# --- the script ----------------------------------------------------------------------------


def test_the_scripts_use_no_cmdlet_and_only_ascii():
    run, env = windows(), {"WSL_DISTRO_NAME": "it's Jos\u00e9"}
    look(run, platform="wsl2", env=env)
    drive_free(run, platform="wsl2", env=env)
    for script in run.scripts:
        assert re.findall(r"\b[A-Z][a-z]+-[A-Z]\w+", script) == []
        assert script.isascii() and "it's" not in script
    assert f"'{_b64("it's Jos\u00e9")}'" in run.scripts[1]


SCRIPTS = [windows_side.FACTS_SCRIPT, windows_side.drive_script("Debian")]


@pytest.mark.parametrize("script", SCRIPTS, ids=["facts", "drive"])
def test_a_script_has_as_many_closing_brackets_as_opening_ones(script):
    script = re.sub(r"'[^']*'", "''", script)
    assert "'" not in script.replace("''", "")
    for opening, closing in ("()", "{}", "[]"):
        assert script.count(opening) == script.count(closing)


def test_a_folder_is_touched_only_on_a_local_drive():
    """A mapped drive whose server is away can hang longer than a look may take."""
    script = windows_side.FACTS_SCRIPT
    near = script[script.index("function Near") : script.index("function Program")]
    assert ".DriveType -eq 'Fixed'" in near and "[IO.File]" not in near
    assert "!(Near $d)){continue}" in script[: script.index("[IO.File]")]


def test_claude_desktops_folders_are_touched_only_on_a_local_drive():
    """A company can keep AppData on a server. What isn't touched is said."""
    script = windows_side.FACTS_SCRIPT
    script = script[script.index("$dirs=") :]
    assert script.startswith("$dirs=@();")
    for folder in ("$c", "$p"):
        guard = script.index(f"if(!(Near {folder})){{Say 'desktop_unseen' {folder}}}else")
        assert guard < script.index("[IO.Directory]")


def test_the_drives_script_asks_for_nothing_but_the_drive():
    """Claude's folders can be on a company's server, which would hold up every disk check."""
    script = windows_side.drive_script("Debian")
    for theirs in ("[IO.File]", "[IO.Directory]", "GetFolderPath", "APPDATA", "'Path'", "claude"):
        assert theirs in windows_side.FACTS_SCRIPT and theirs not in script
    for its_own in ("Lxss", "AvailableFreeSpace"):
        assert its_own in script and its_own not in windows_side.FACTS_SCRIPT


def test_a_registry_that_cant_be_read_still_gives_the_space_of_c():
    script = windows_side.drive_script("Debian")
    lookup = script[script.index("$drive='C:';try{") : script.index("Say 'drive_free'")]
    assert "Lxss" in lookup and "}catch{};" in lookup


# --- the drive -----------------------------------------------------------------------------


def test_the_drive_has_a_short_memory_of_its_own(now):
    run = windows(drive_free=7)
    for _ in range(2):
        assert drive_free(run, platform="wsl2", env=ENV) == 7
        assert look(run, platform="wsl2", env=ENV).state == "there"
    assert len(run.calls) == 2
    now[0] += 5.1
    assert drive_free(run, platform="wsl2", env=ENV) == 7 and len(run.calls) == 3


def test_a_drive_that_cannot_be_read_isnt_asked_about_twice():
    for run in (windows(drive_free=None), windows(drive_free="many"), Windows(refuse=REFUSED)):
        for _ in range(2):
            assert drive_free(run, platform="wsl2", env=ENV) is None
        assert len(run.calls) == 1


def test_nobody_asks_for_the_drive_off_wsl2():
    must_not_run = Raises(AssertionError("asked"))
    assert drive_free(must_not_run, platform="linux", env=ENV) is None


def test_a_folder_that_hangs_does_not_touch_the_disk_check_or_the_task(tmp_path):
    """Only who asks for Claude's folders can meet one on a server that is away."""
    played = windows(drive_free=1)

    def run(cmd, **how):
        if "GetFolderPath" in base64.b64decode(cmd[4]).decode("utf-16-le"):
            raise TimeoutExpired(cmd, how["timeout"])
        return played(cmd, **how)

    assert disk_usage(run, platform="wsl2", env=ENV)(tmp_path).free == 1
    assert windows_task.look(run, env=ENV).state == "absent"


def test_a_silence_counts_for_the_drive_and_for_the_look(hangs):
    assert drive_free(hangs, platform="wsl2", env=ENV) is None
    assert look(hangs, platform="wsl2", env=ENV).state == "unknown"
    windows_side.forget()
    assert look(hangs, platform="wsl2", env=ENV).state == "unknown"
    assert drive_free(hangs, platform="wsl2", env=ENV) is None
    assert hangs.calls == 2


def test_the_drive_waits_for_a_look_and_takes_its_silence(monkeypatch, hangs):
    go = threading.Event()
    looks = AtOnce(monkeypatch, after(go, hangs))
    looks.start()
    free = []
    other = threading.Thread(
        target=lambda: free.append(drive_free(looks.run, platform="wsl2", env=ENV)), daemon=True
    )
    other.start()
    with looks._changed:
        assert looks._changed.wait_for(lambda: len(looks._there) == 2, 10)
    go.set()
    other.join(10)
    assert looks.end()[0].state == "unknown" and free == [None] and looks.calls == 1


# --- the rest ------------------------------------------------------------------------------


def test_the_smaller_disk_counts(tmp_path, monkeypatch):
    here = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: here)
    for free in (7, here.free * 1000):
        windows_side.forget()
        usage = disk_usage(windows(drive_free=free), platform="wsl2", env=ENV)
        found = usage(tmp_path)
        assert found == (here.total, here.used, min(free, here.free)) and found.free == found[2]
        said = " on the Windows drive" if free < here.free else ""
        assert windows_side.on_drive(found.free) == said


def test_a_drive_that_cannot_be_read_changes_nothing(tmp_path, hangs, monkeypatch):
    real = shutil.disk_usage(tmp_path)
    monkeypatch.setattr(shutil, "disk_usage", lambda _path: real)
    assert disk_usage(hangs, platform="wsl2", env=ENV)(tmp_path) == real
    windows_side.forget()
    unread = windows(drive_free=None)
    assert disk_usage(unread, platform="wsl2", env=ENV)(tmp_path) == real
    assert disk_usage(Raises(AssertionError()), platform="linux", env=ENV)(tmp_path) == real


@pytest.mark.parametrize(
    "path, theirs",
    [
        ("/mnt/c/Users/me/.local/bin/claude.exe", True),
        ("/mnt/c/Users/me/AppData/Roaming/npm/claude", True),
        ("/home/me/.local/bin/claude", False),
        ("/mnt/data/bin/claude", False),
        (Path("/mnt/d/claude.exe"), True),
    ],
)
def test_whose_program_it_is(path, theirs):
    assert is_windows_program(path) is theirs


def test_a_windows_path_as_linux_names_it():
    asked = []

    def run(cmd, **how):
        asked.append((cmd, how["timeout"]))
        return RunResult(0, "/mnt/c/Users/José O'Neil\n", "")

    assert to_linux(run, "C:\\Users\\José O'Neil") == Path("/mnt/c/Users/José O'Neil")
    assert asked == [(["wslpath", "-u", "C:\\Users\\José O'Neil"], 30)]


def test_a_wslpath_that_hung_isnt_waited_for_again():
    hangs = Raises(subprocess.TimeoutExpired("wslpath", 30))
    assert to_linux(hangs, "C:\\x") is to_linux(hangs, "C:\\y") is None
    assert hangs.calls == 1


@pytest.mark.parametrize(
    "said",
    [
        RunResult(1, "", "wslpath: Z:\\x"),
        RunResult(127, "", "command not found: wslpath"),
        RunResult(0, "\n", ""),
        OSError(13, "Permission denied"),
        subprocess.TimeoutExpired("wslpath", 30),
    ],
)
def test_a_windows_path_linux_has_no_name_for(said):
    def run(_cmd, **_how):
        if isinstance(said, Exception):
            raise said
        return said

    assert to_linux(run, "Z:\\x") is None
