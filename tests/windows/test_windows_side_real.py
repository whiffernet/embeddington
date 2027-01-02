"""The facts script of `installer.windows_side`, in Windows' own PowerShell."""

import os
import subprocess
import time
from types import SimpleNamespace

import pytest

from installer import windows_side

pytestmark = pytest.mark.skipif(os.name != "nt", reason="needs Windows")

NOWHERE = windows_side.Place("no-such-system", "nobody")


def facts(**env):
    """What the script says with these variables changed; None takes one away."""
    changed = {**{name.upper(): value for name, value in os.environ.items()}, **env}
    changed = {name: str(value) for name, value in changed.items() if value is not None}

    def run(argv, *, stdin_devnull, errors, timeout, own_session):
        # The module names PowerShell as Linux sees it.
        done = subprocess.run(
            ["powershell.exe", *argv[1:]],
            env=changed,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors=errors,
            timeout=timeout,
        )
        return SimpleNamespace(rc=done.returncode, out=done.stdout, err=done.stderr)

    body = windows_side.facts_script(NOWHERE.distro)
    answer = windows_side.ask(run, body, who=NOWHERE, sleep=time.sleep, **windows_side.LOOK)
    assert answer.kind == "ok", answer
    return windows_side.read_facts(answer.data)


def program(folder, name="claude.exe"):
    """An empty file with a program's name; returns its path."""
    folder.mkdir(parents=True)
    (folder / name).write_bytes(b"")
    return str(folder / name)


def test_the_folders_are_those_of_the_environment():
    found = facts()
    assert found.profile == os.environ["USERPROFILE"]
    assert found.roaming == os.environ["APPDATA"]
    assert found.local == os.environ["LOCALAPPDATA"]


def test_a_missing_variable_is_looked_up():
    assert facts(APPDATA=None).roaming.lower() == os.environ["APPDATA"].lower()


def test_a_system_that_isnt_there_gets_the_free_space_of_c():
    assert facts().drive_free > 0


def test_odd_letters_in_a_folder_arrive_unchanged(tmp_path):
    odd = tmp_path / "José O'Neil"
    claude = program(odd / ".local" / "bin")
    found = facts(USERPROFILE=odd, CLAUDE_CONFIG_DIR=odd / "conf")
    assert (found.profile, found.claude) == (str(odd), claude)
    assert found.claude_config == str(odd / "conf")


def test_claude_desktops_folders_are_listed(tmp_path):
    roaming, local = tmp_path / "roaming", tmp_path / "local"
    packaged = local / "Packages" / "Claude_test" / "LocalCache" / "Roaming" / "Claude"
    assert facts(APPDATA=roaming, LOCALAPPDATA=local).desktop_dirs == ()
    packaged.mkdir(parents=True)
    (local / "Packages" / "Claude_empty").mkdir()
    assert facts(APPDATA=roaming, LOCALAPPDATA=local).desktop_dirs == (str(packaged),)
    (roaming / "Claude").mkdir(parents=True)
    both = (str(roaming / "Claude"), str(packaged))
    assert facts(APPDATA=roaming, LOCALAPPDATA=local).desktop_dirs == both


def test_claude_desktops_own_program_isnt_taken_for_claude_code(tmp_path):
    here = facts(USERPROFILE=tmp_path)
    if here.claude or here.claude_script:  # the registry's Path comes before the one made here
        pytest.skip("this PC has Claude Code on its Path")
    apps = tmp_path / "Microsoft" / "WindowsApps"
    program(apps)
    script = program(tmp_path / "npm", "claude.cmd")
    unused = next(one for one in "QRSTUVWXYZ" if not os.path.exists(f"{one}:\\"))
    path = f"{os.environ['PATH']};{unused}:\\gone;{apps}\\;{tmp_path / 'npm'}"
    found = facts(USERPROFILE=tmp_path, PATH=path)
    assert (found.claude, found.claude_script) == (None, script)
    claude = program(tmp_path / "bin")
    found = facts(USERPROFILE=tmp_path, PATH=f'{path};"{tmp_path / "bin"}"')
    assert (found.claude, found.claude_script) == (claude, None)
