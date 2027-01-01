"""An update that an older version began: when `installer.handover` takes it over, and how."""

import ast
import os
import signal
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

from installer import cli, handover

REPO = Path(__file__).resolve().parents[2]
COMMIT = "c" * 40
# The files that an older version's update imports first after its pull, and nothing before them.
FIRST = (
    "installer/release_import.py",
    "installer/engine/bundle.py",
    "installer/engine/edits_change.py",
    "installer/engine/pending.py",
    "installer/engine/release_cards.py",
    "installer/engine/release_changes.py",
    "installer/engine/release_verbs.py",
    "installer/engine/settings.py",
)
OURS = {"installer", "consumer", "embeddington"}


class Replaced(Exception):
    """Stands in for the moment in which the process becomes another one."""


@pytest.fixture
def old(monkeypatch):
    """An older version's `installer.cli` that is loaded, with nothing running."""
    source = (
        """
def main(work): return work()
def _menu(args, work): return _update_flow(args, work)
def _update_flow(args, work): return _update_body(args, work)
def _update_body(args, work):
    pre = "%s"
    return work()
"""
        % COMMIT
    )
    module = types.ModuleType("installer.cli")
    exec(source, vars(module))
    monkeypatch.setitem(sys.modules, "installer.cli", module)
    monkeypatch.delenv(handover.UPDATED_FROM, raising=False)
    monkeypatch.setattr(sys, "argv", ["/c/.venv/bin/embeddington", "update"])
    monkeypatch.setattr(sys, "orig_argv", ["py", "/c/.venv/bin/embeddington", "update"])
    return module


@pytest.fixture
def waiting(monkeypatch):
    """What was registered to run when the process ends."""
    found = []
    monkeypatch.setattr(handover.atexit, "register", lambda *call: found.append(call))
    before = {number: signal.getsignal(number) for number in handover.STOPS}
    yield found
    for number, handler in before.items():
        signal.signal(number, handler)


def asked(**flags):
    return types.SimpleNamespace(**{"yes": False, **flags})


def handed_over(waiting):
    """The command of the one hand-over that waits."""
    ((_start, command),) = waiting
    return command


def test_an_older_update_ends_and_the_same_command_waits_to_start(old, waiting, monkeypatch):
    with pytest.raises(SystemExit) as ended:
        old._update_flow(asked(), handover._take_over)
    assert ended.value.code == 1  # what the process ends with when the new one can't start
    assert handed_over(waiting) == [sys.executable, "/c/.venv/bin/embeddington", "update"]
    assert os.environ[handover.UPDATED_FROM] == COMMIT
    monkeypatch.delenv(handover.UPDATED_FROM)


@pytest.mark.parametrize(
    "argv",
    [
        ["-c", "update", "--yes", "--json"],  # the app's child
        ["-c", "install", "--answers", "/s/answers-1.json", "--json"],
        ["/c/.venv/bin/embeddington-setup", "--yes"],  # the nightly line
    ],
)
def test_every_option_of_the_command_is_kept(old, waiting, monkeypatch, argv):
    """Python's own options too: ``-c`` keeps its program, which `sys.argv` doesn't have."""
    whole = ["py", "-P", "-c", "import x", *argv[1:]] if argv[0] == "-c" else ["py", *argv]
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sys, "orig_argv", whole)
    with pytest.raises(SystemExit):
        old._update_flow(asked(yes=True), handover._take_over)
    assert handed_over(waiting) == [sys.executable, *whole[1:]]
    monkeypatch.delenv(handover.UPDATED_FROM)


def test_a_person_who_chose_update_in_the_menu_isnt_asked_again(old, waiting, monkeypatch):
    monkeypatch.setattr(sys, "argv", ["/c/.venv/bin/embeddington-setup"])
    monkeypatch.setattr(sys, "orig_argv", ["py", "/c/.venv/bin/embeddington-setup"])
    with pytest.raises(SystemExit):
        old._menu(asked(), handover._take_over)
    assert handed_over(waiting)[1:] == ["/c/.venv/bin/embeddington-setup", "--update"]
    monkeypatch.delenv(handover.UPDATED_FROM)


def test_the_menu_of_the_command_becomes_its_update(old, waiting, monkeypatch):
    """`embeddington install` shows the menu too, and has no ``--update``."""
    command = types.ModuleType("installer.command")
    exec("def main(menu, args, work): return menu(args, work)", vars(command))
    monkeypatch.setitem(sys.modules, "installer.command", command)
    monkeypatch.setattr(sys, "argv", ["/c/.venv/bin/embeddington", "install"])
    monkeypatch.setattr(sys, "orig_argv", ["py", "/c/.venv/bin/embeddington", "install"])
    with pytest.raises(SystemExit):
        command.main(old._menu, asked(), handover._take_over)
    assert handed_over(waiting)[1:] == ["/c/.venv/bin/embeddington", "update"]
    monkeypatch.delenv(handover.UPDATED_FROM)


def run_in(name, **local):
    """Call `_take_over` from a function called ``name`` that has these variables."""
    space = {"work": handover._take_over}
    exec(f"def {name}({', '.join(local)}): return work()", space)
    return space[name](**local)


@pytest.mark.parametrize(
    "name, local",
    [("flow_json_verb", {"kind": "update-result"}), ("apply_install", {"mode": "update"})],
)
def test_an_update_whose_steps_are_over_counts_while_its_document_is_made(
    old, waiting, name, local, monkeypatch
):
    with pytest.raises(SystemExit):
        run_in(name, **local)
    assert len(waiting) == 1
    monkeypatch.delenv(handover.UPDATED_FROM)


@pytest.mark.parametrize(
    "name, local",
    [
        ("flow_json_verb", {"kind": "start-result"}),
        ("apply_install", {"mode": "repair"}),
        ("apply_install", {"mode": None}),
        ("status_document", {}),
    ],
)
def test_another_command_of_an_older_version_goes_on(old, waiting, name, local):
    assert run_in(name, **local) is None
    assert waiting == []


def test_a_new_version_goes_on(old, waiting):
    old._load_the_program = lambda: None
    assert old._update_flow(asked(), handover._take_over) is None
    assert waiting == []


def test_a_new_version_that_is_still_being_loaded_goes_on(old, waiting):
    """``update --json`` imports `installer.cli` while it runs, and that isn't whole until later."""
    del old.main
    assert run_in("flow_json_verb", kind="update-result") is None
    assert waiting == []


def test_nothing_happens_without_the_installer(waiting, monkeypatch):
    """The MCP server and the updater load files of ours, and never `installer.cli`."""
    monkeypatch.delitem(sys.modules, "installer.cli")
    assert run_in("flow_json_verb", kind="update-result") is None
    assert waiting == []


def test_it_happens_once(old, waiting, monkeypatch):
    monkeypatch.setenv(handover.UPDATED_FROM, "")
    assert old._update_flow(asked(), handover._take_over) is None
    assert waiting == []


def test_a_thread_cant_hand_over(old, waiting):
    """SystemExit ends only the thread there, and the rest of the program would be replaced."""
    ended = []

    def work():
        ended.append(old._update_flow(asked(), handover._take_over))

    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    assert (ended, waiting) == ([None], [])


def test_this_version_has_what_tells_it_from_an_older_one():
    """Without this name every new version would be taken for an old one."""
    assert hasattr(cli, handover.SINCE_PRELOAD)


@pytest.mark.parametrize("as_json", [False, True])
def test_the_person_is_told_in_one_sentence(monkeypatch, capsys, as_json):
    ran = []

    def execv(path, command):
        ran.append((path, command))
        raise Replaced

    monkeypatch.setattr(handover.os, "execv", execv)
    command = ["/c/py", "/c/embeddington", "update", *["--json"] * as_json]
    with pytest.raises(Replaced):
        handover._start(command)
    said = capsys.readouterr()
    sentence = "The new version is in. The update now starts again with it.\n"
    assert (said.out, said.err) == (("", sentence) if as_json else (sentence, ""))
    assert ran == [("/c/py", command)]


def test_a_start_that_fails_is_said(monkeypatch, capsys):
    def execv(_path, _command):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(handover.os, "execv", execv)
    handover._start(["/c/py", "update"])  # returns: the process then ends with its own code, 1
    said = capsys.readouterr().err
    assert "couldn't be started" in said and "Permission denied" in said
    assert "Run the same command again" in said


def test_a_closed_output_doesnt_stop_the_start(monkeypatch):
    class Closed:
        def write(self, _text):
            raise BrokenPipeError

        def flush(self):
            raise BrokenPipeError

    def execv(_path, _command):
        raise Replaced

    monkeypatch.setattr(handover.os, "execv", execv)
    monkeypatch.setattr(sys, "stdout", Closed())
    monkeypatch.setattr(sys, "stderr", Closed())
    with pytest.raises(Replaced):
        handover._start(["/c/py", "update"])


# A whole process: an older update that hands over, and a stop that arrives on the way out.
# The command that starts again is this program, which then only says so.
ENDING = """
import os, signal, sys, threading, time, types
from installer import stopping
if "EMBEDDINGTON_UPDATED_FROM" in os.environ:
    print("the new run")
    sys.exit(0)
# As a terminal starts it. A shell's background job, and all it starts, has Ctrl-C ignored.
signal.signal(signal.SIGINT, signal.default_int_handler)
for other in (signal.SIGTERM, signal.SIGHUP):
    signal.signal(other, signal.SIG_DFL)
moment, number = sys.argv[1], int(sys.argv[2])
old = types.ModuleType("installer.cli")
exec("def main(): pass\\ndef _update_flow(args, work): return work()", vars(old))
sys.modules["installer.cli"] = old

def late():  # Python waits for this thread once the main one is through
    while threading.main_thread().is_alive():
        time.sleep(0.01)
    time.sleep(0.1)
    os.kill(os.getpid(), number)
    time.sleep(0.3)

def work():
    if moment == "thread":
        threading.Thread(target=late).start()
    try:
        import installer.handover
    finally:
        if moment == "unwinding":
            os.kill(os.getpid(), number)
            time.sleep(0.1)

sys.exit(stopping.run(lambda: old._update_flow(None, work)))
"""


def end(moment, number):
    env = {k: v for k, v in os.environ.items() if k != handover.UPDATED_FROM}
    return subprocess.run(
        [sys.executable, "-c", ENDING, moment, str(int(number))],
        cwd=REPO,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("moment", ["unwinding", "thread"])
def test_a_stop_during_the_hand_over_is_the_end(moment, number):
    done = end(moment, number)
    assert "the new run" not in done.stdout and "starts again" not in done.stdout, done
    assert done.returncode != 0
    if moment == "unwinding":
        assert done.returncode == 128 + number
        assert done.stderr == "Stopped. Run it again when you're ready.\n"


def test_without_a_stop_the_same_process_becomes_the_new_run():
    done = end("never", 0)
    assert (done.returncode, done.stderr) == (0, "")
    assert done.stdout.endswith("starts again with it.\nthe new run\n")


def test_a_signal_that_is_ignored_stays_ignored(old, waiting, monkeypatch):
    """``nohup`` starts a program that way, and a closed terminal may not stop it."""
    signal.signal(signal.SIGHUP, signal.SIG_IGN)  # `waiting` puts it back
    with pytest.raises(SystemExit):
        old._update_flow(asked(), handover._take_over)
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    monkeypatch.delenv(handover.UPDATED_FROM)


@pytest.mark.parametrize("name", FIRST)
def test_the_files_that_older_updates_import_first_import_it_first(name):
    """Before anything else of ours: that is where an older module would be missing something."""
    for node in ast.parse((REPO / name).read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Import):
            found = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            found = [node.module or "."]
        else:
            continue
        if any(module.split(".")[0] in OURS | {""} for module in found):
            assert found == ["installer.handover"]
            return
    pytest.fail(f"{name} doesn't import installer.handover")


def test_it_needs_nothing_else_of_ours():
    source = (REPO / "installer/handover.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
        names += [node.module or ""] if isinstance(node, ast.ImportFrom) else []
        assert not OURS & {name.split(".")[0] for name in names}
