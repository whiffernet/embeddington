"""The desktop-config change on WSL2, for Claude Desktop on Windows. Windows is played."""

import json
import os
from pathlib import Path

import pytest

from installer import command, desktop, runner, windows_claude, windows_side
from installer.engine import context, pending
from installer.engine.appliers import DesktopConfig
from installer.engine.context import EngineContext
from installer.errors import NotAsShown, SetupError
from installer.runner import RunResult, TimeoutExpired
from installer.windows_side import Place
from tests.installer.test_windows_side import windows
from tests.installer.test_windows_task import ENV, linux_user  # noqa: F401 (an autouse fixture)

KEY = desktop.DESKTOP_KEY
FILE = "claude_desktop_config.json"
STAMP = "20261205-120000"  # FIXED_NOW in the engine conftest
CANARY = "sk-canary-4711"
OTHER_SPEC = {"command": "npx", "env": {"TOKEN": CANARY}}
NODE = {"command": "node", "args": [CANARY], "env": {"TOKEN": CANARY}}
HERE = Place("Ubuntu-24.04", "tester")
ROAMING, STORE = r"C:\Roaming\Claude", r"C:\Packages\Claude_x\LocalCache\Roaming\Claude"
SERVER = r"\\files\anna\Claude"
QUIT = "Quit Claude Desktop first, also its icon next to the clock."
OPEN = "Open Claude Desktop again. If it was still open, quit it completely first."


class Pc:
    """A `run` for a WSL2 whose Windows has Claude Desktop in ``folders``."""

    def __init__(self, tmp_path, folders, unseen):
        self.drives = {name: tmp_path / "c" / str(n) for n, name in enumerate(folders)}
        for folder in self.drives.values():
            folder.mkdir(parents=True)
        self.files = [folder / FILE for folder in self.drives.values()]
        self.windows = windows(desktop_dirs=list(folders), desktop_unseen=list(unseen))

    def __call__(self, cmd, **how):
        if cmd[:2] == ["wslpath", "-u"]:
            found = self.drives.get(cmd[2])
            return RunResult(0, f"{found}\n", "") if found else RunResult(1, "", "no")
        return self.windows(cmd, **how)


@pytest.fixture
def pc(ctx_factory, tmp_path):
    """Build ``(ctx, pc)``: ``pc(ROAMING, STORE, unseen=[...])``."""

    def make(*folders, unseen=(), **how):
        machine = Pc(tmp_path, folders, unseen)
        return ctx_factory(platform="wsl2", run=machine, env=dict(ENV), **how), machine

    return make


def put(path, entry=None, **top):
    """Write Claude Desktop's file and return its bytes."""
    servers = {"other": OTHER_SPEC} | ({} if entry is None else {KEY: entry})
    path.write_text(json.dumps({**top, "mcpServers": servers}, indent=2), encoding="utf-8")
    return path.read_bytes()


def spec(ctx, folder=None, place=HERE):
    return windows_claude.desktop_entry(folder or ctx.repo_root, place, env=ctx.env, home=ctx.home)


def servers(path):
    return json.loads(path.read_text("utf-8"))["mcpServers"]


def text_of(preview):
    return json.dumps(preview.to_dict(), ensure_ascii=False)


def backup_of(path):
    return path.with_name(f"{path.name}.embeddington-backup-{STAMP}")


def refused(call, *args):
    with pytest.raises(SetupError) as exc:
        call(*args)
    assert CANARY not in exc.value.friendly + exc.value.fix
    return exc.value


def test_a_file_from_notepad(pc):
    ctx, machine = pc(ROAMING)
    [path] = machine.files
    before = b"\xef\xbb\xbf" + json.dumps({"mcpServers": {"other": OTHER_SPEC}}).encode()
    path.write_bytes(before)
    DesktopConfig().apply(ctx, {})
    assert servers(path) == {"other": OTHER_SPEC, KEY: spec(ctx)}
    assert backup_of(path).read_bytes() == before


def test_it_works_on_a_drive_that_keeps_no_modes(pc, monkeypatch):
    ctx, machine = pc(ROAMING)
    put(machine.files[0])

    def refuse(*_a, **_k):
        raise PermissionError("Operation not permitted")

    for name in ("chmod", "utime"):
        monkeypatch.setattr(os, name, refuse)
    DesktopConfig().apply(ctx, {})
    assert servers(machine.files[0])[KEY] == spec(ctx)


def test_the_preview_says_what_to_do_first_and_last(pc):
    ctx, machine = pc(ROAMING)
    [path] = machine.files
    put(path)
    preview = DesktopConfig().preview(ctx, {})
    assert (preview.steps[0], preview.steps[-1]) == (QUIT, OPEN)
    assert preview.title == "Add embeddington to Claude Desktop on Windows"
    assert preview.backup == str(backup_of(path)) and preview.backup in preview.undo
    assert f"{KEY} runs: wsl.exe {' '.join(spec(ctx)['args'])}" in preview.after
    assert CANARY not in text_of(preview)
    assert DesktopConfig().apply(ctx, {}).endswith(OPEN)


def test_the_preview_names_another_systems_install_and_hides_other_settings(pc):
    ctx, machine = pc(ROAMING)
    theirs = {**spec(ctx, place=Place("Ubuntu-22.04", "me")), "env": {"TOKEN": CANARY}}
    put(machine.files[0], theirs)
    assert DesktopConfig().is_done(ctx, {}) is False
    preview = DesktopConfig().preview(ctx, {})
    shown = text_of(preview)
    assert "Ubuntu-22.04" in shown and CANARY not in shown and "Replace the" in shown
    assert preview.title == "Point Claude Desktop on Windows at this embeddington"


def test_the_preview_says_replace_for_another_program(pc):
    ctx, machine = pc(ROAMING)
    put(machine.files[0], NODE)
    shown = text_of(DesktopConfig().preview(ctx, {}))
    assert "another program" in shown and "Replace the" in shown
    assert "Add the" not in shown and CANARY not in shown
    DesktopConfig().apply(ctx, {})
    assert servers(machine.files[0])[KEY] == spec(ctx)


def test_our_own_old_entry_is_updated(pc):
    ctx, machine = pc(ROAMING)
    put(machine.files[0], spec(ctx, "/gone"))
    assert DesktopConfig().is_done(ctx, {}) is False
    shown = text_of(DesktopConfig().preview(ctx, {}))
    assert "/gone" in shown and "Update the" in shown and "Replace" not in shown


def test_both_files_get_the_entry_when_the_store_folder_exists(pc):
    ctx, machine = pc(ROAMING, STORE)
    before = [put(path, theme=str(n)) for n, path in enumerate(machine.files)]
    preview = DesktopConfig().preview(ctx, {})
    result = DesktopConfig().apply(ctx, {})
    for path, old in zip(machine.files, before, strict=True):
        assert servers(path) == {"other": OTHER_SPEC, KEY: spec(ctx)}
        assert backup_of(path).read_bytes() == old
        assert str(backup_of(path)) in preview.backup and str(backup_of(path)) in result
        assert f"copy {backup_of(path)} back over {path}" in preview.undo
    assert DesktopConfig().is_done(ctx, {}) is True
    assert DesktopConfig().preview(ctx, {}).steps == []


def test_one_right_file_is_not_enough_and_stays_as_it_is(pc):
    ctx, machine = pc(ROAMING, STORE)
    right = put(machine.files[0], {**spec(ctx), "env": {}})
    assert DesktopConfig().is_done(ctx, {}) is False
    preview = DesktopConfig().preview(ctx, {})
    assert f"Create {machine.files[1]} with the {KEY} entry." in preview.steps
    assert preview.backup is None and f"Delete {machine.files[1]}" in preview.undo
    DesktopConfig().apply(ctx, {})
    assert machine.files[0].read_bytes() == right
    assert servers(machine.files[1]) == {KEY: spec(ctx)}


def test_a_folder_that_is_not_there_is_never_made(pc):
    ctx, machine = pc(ROAMING)
    machine.files[0].parent.rmdir()
    for act in (DesktopConfig().is_done, DesktopConfig().preview, DesktopConfig().apply):
        err = refused(act, ctx, {})
        assert err.code == "EMB-72" and str(machine.files[0]) in err.friendly
    assert not machine.files[0].parent.exists()


def test_without_claude_desktop_it_says_so(pc):
    ctx, _ = pc()
    err = refused(DesktopConfig().preview, ctx, {})
    assert err.code == "EMB-72" and "isn't installed in Windows" in err.friendly


def test_a_silent_windows_is_no_missing_claude_desktop(pc):
    ctx, machine = pc(ROAMING)
    machine.windows.answer = TimeoutExpired("powershell.exe", 30)
    err = refused(DesktopConfig().preview, ctx, {})
    assert err.code == "EMB-72" and "Windows didn't answer" in err.friendly
    assert "installed" not in err.friendly


def test_a_folder_on_a_server_is_no_missing_claude_desktop(pc):
    ctx, _ = pc(unseen=[SERVER])
    err = refused(DesktopConfig().preview, ctx, {})
    assert err.code == "EMB-72" and SERVER in err.friendly and "installed" not in err.friendly
    assert json.dumps(spec(ctx)) in err.fix  # so that it can be added by hand


def test_a_folder_on_a_server_is_named_beside_one_that_is_changed(pc):
    ctx, machine = pc(STORE, unseen=[SERVER])
    assert any(SERVER in line for line in DesktopConfig().preview(ctx, {}).before)
    assert SERVER in DesktopConfig().apply(ctx, {})
    assert servers(machine.files[0]) == {KEY: spec(ctx)}
    assert DesktopConfig().is_done(ctx, {}) is True


@pytest.mark.parametrize("bad", [b"{ no " + CANARY.encode(), b"[]", b"\xff\xfe{\x00}\x00"])
def test_a_file_that_is_not_json_is_left_alone(pc, bad):
    """Both are looked at before the first is written."""
    ctx, machine = pc(ROAMING, STORE)
    good = put(machine.files[0])
    machine.files[1].write_bytes(bad)
    err = refused(DesktopConfig().apply, ctx, {})
    assert err.code == "EMB-72" and str(machine.files[1]) in err.friendly
    assert [path.read_bytes() for path in machine.files] == [good, bad]


def test_it_takes_no_settings(pc):
    ctx, machine = pc(ROAMING)
    assert refused(DesktopConfig().preview, ctx, {"x": "1"}).code == "EMB-72"
    assert machine.windows.calls == []


def busy(monkeypatch, path):
    """Windows refuses to replace ``path``, as when Claude Desktop has it open."""
    real = os.replace

    def replace(src, dst):
        if Path(dst) == path:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(os, "replace", replace)


def test_a_file_in_use_stays_whole_and_is_named(pc, monkeypatch):
    ctx, machine = pc(ROAMING)
    [path] = machine.files
    before = put(path)
    busy(monkeypatch, path)
    err = refused(DesktopConfig().apply, ctx, {})
    assert err.code == "EMB-82" and str(path) in err.friendly and "Quit Claude Desktop" in err.fix
    assert str(backup_of(path)) in err.friendly and "already changed" not in err.friendly
    assert path.read_bytes() == before == backup_of(path).read_bytes()
    assert sorted(path.parent.iterdir()) == sorted([path, backup_of(path)])


def test_when_the_second_file_fails_the_first_is_named(pc, monkeypatch):
    ctx, machine = pc(ROAMING, STORE)
    one, two = machine.files
    put(one)
    before = put(two)
    busy(monkeypatch, two)
    err = refused(DesktopConfig().apply, ctx, {})
    assert f"{one} was already changed" in err.friendly and str(backup_of(one)) in err.friendly
    assert two.read_bytes() == before and servers(one)[KEY] == spec(ctx)
    monkeypatch.undo()
    assert DesktopConfig().is_done(ctx, {}) is False


@pytest.mark.parametrize("how", ["no name", "not mounted", "not allowed"])
def test_a_file_linux_cannot_reach_isnt_to_be_moved(pc, monkeypatch, how):
    """It may be healthy, and moving it would cost the person their other servers."""
    ctx, machine = pc(ROAMING)
    [path] = machine.files
    if how == "no name":
        machine.drives.clear()
    elif how == "not mounted":
        path.parent.rmdir()
    else:
        path.mkdir()  # reading it is an OSError, also for root
    err = refused(DesktopConfig().preview, ctx, {})
    assert err.code == "EMB-72" and "move" not in err.fix.lower()
    assert "Linux can read" in err.fix and json.dumps(spec(ctx)) in err.fix


def test_a_file_with_bad_contents_is_to_be_fixed_or_moved(pc):
    ctx, machine = pc(ROAMING)
    for bad in (b"{ no", b"\xff\xfe{\x00}\x00"):
        machine.files[0].write_bytes(bad)
        assert "Fix or move" in refused(DesktopConfig().preview, ctx, {}).fix


@pytest.mark.parametrize("old, verb", [(None, "add"), (NODE, "replace"), ("/gone", "update")])
def test_the_error_says_what_was_being_done(pc, monkeypatch, old, verb):
    ctx, machine = pc(ROAMING)
    put(machine.files[0], spec(ctx, old) if isinstance(old, str) else old)
    busy(monkeypatch, machine.files[0])
    err = refused(DesktopConfig().apply, ctx, {})
    assert f"Couldn't {verb} the {KEY} entry in {machine.files[0]}" in err.friendly


def test_a_character_that_cannot_be_written_gets_its_own_advice(pc):
    ctx, machine = pc(ROAMING)
    before = b'{"mcpServers": {"other": {"command": "\\ud800"}}}'
    machine.files[0].write_bytes(before)
    err = refused(DesktopConfig().apply, ctx, {})
    assert err.code == "EMB-82" and "character" in err.fix and "Quit" not in err.fix
    assert str(machine.files[0]) in err.fix and machine.files[0].read_bytes() == before


def test_one_folder_under_two_names_is_changed_once(pc):
    ctx, machine = pc(ROAMING, STORE)
    one, two = machine.files
    two.parent.rmdir()
    two.parent.symlink_to(one.parent)
    put(one)
    assert str(two) not in text_of(DesktopConfig().preview(ctx, {}))
    DesktopConfig().apply(ctx, {})
    assert servers(one)[KEY] == spec(ctx) and DesktopConfig().is_done(ctx, {})


def test_plain_linux_is_told_both_places(ctx_factory):
    err = refused(DesktopConfig().preview, ctx_factory(platform="linux"), {})
    for said in (err.friendly, err.fix):
        assert "Mac" in said and "WSL2" in said


# --- from `embeddington propose` to the approval -------------------------------------------


@pytest.fixture
def wsl2(tmp_path, monkeypatch):
    """This computer is a WSL2 as `EngineContext.production` sees one: `sys.platform` is linux."""

    def make(*folders, **how):
        machine = Pc(tmp_path, folders, how.get("unseen", ()))
        monkeypatch.setattr(context, "this_platform", lambda: "wsl2")
        monkeypatch.setattr(context, "is_interactive", lambda: True)
        monkeypatch.setattr(runner, "run", machine)
        monkeypatch.setattr("builtins.input", lambda *_a: "y")
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        monkeypatch.setenv("EMBEDDINGTON_HOME", str(tmp_path / "state"))
        for name, value in ENV.items():
            monkeypatch.setenv(name, value)
        for name in ("EMBEDDINGTON_YES", "CLAUDECODE"):
            monkeypatch.delenv(name, raising=False)
        return machine

    return make


def propose(capsys):
    """``embeddington propose desktop-config --json``: its exit code and the proposal."""
    code = command.main(["propose", "desktop-config", "--json"])
    return code, json.loads(capsys.readouterr().out)["proposal"]


def test_the_command_proposes_and_the_approval_writes(wsl2, capsys):
    machine = wsl2(ROAMING, STORE)
    for path in machine.files:
        put(path)
    code, proposal = propose(capsys)
    assert code == 3 and proposal["preview"]["steps"][0] == QUIT
    assert all(KEY not in servers(path) for path in machine.files)
    assert command.main(["approve", proposal["id"]]) == 0
    said = capsys.readouterr()
    assert CANARY not in said.out + said.err
    assert all(servers(path)[KEY]["command"] == "wsl.exe" for path in machine.files)
    assert propose(capsys)[0] == 0  # already done


@pytest.mark.parametrize("which", [0, 1])
def test_a_change_after_the_preview_is_noticed_in_either_file(wsl2, capsys, tmp_path, which):
    machine = wsl2(ROAMING, STORE)
    for path in machine.files:
        put(path)
    _, proposal = propose(capsys)
    ctx = EngineContext.production(tmp_path / "repo")
    prepared = pending.prepare_approval(ctx, proposal["id"])
    put(machine.files[which], NODE)
    before = [path.read_bytes() for path in machine.files]
    assert refused(pending.apply_prepared, ctx, prepared).code == "EMB-72"
    assert [path.read_bytes() for path in machine.files] == before
    assert pending.get(ctx, proposal["id"]).status == "pending"


def test_an_entry_that_came_after_the_last_look_is_not_replaced(pc):
    ctx, machine = pc(ROAMING)
    put(machine.files[0])
    preview = DesktopConfig().preview(ctx, {})
    before = put(machine.files[0], NODE)
    assert isinstance(refused(DesktopConfig().apply_seen, ctx, {}, preview), NotAsShown)
    assert machine.files[0].read_bytes() == before


def test_a_windows_that_goes_silent_after_the_change_is_no_failure(pc):
    ctx, machine = pc(ROAMING)
    DesktopConfig().apply(ctx, {})
    windows_side.forget()
    machine.windows.answer = TimeoutExpired("powershell.exe", 30)
    assert DesktopConfig().took(ctx, {}) is True


def test_an_entry_that_is_gone_after_the_change_didnt_take(pc):
    """As when Claude Desktop was still open and wrote its file over ours."""
    ctx, machine = pc(ROAMING)
    DesktopConfig().apply(ctx, {})
    put(machine.files[0])
    assert DesktopConfig().took(ctx, {}) is False


@pytest.mark.parametrize(
    "old, new",
    [
        (NODE, {**NODE, "args": ["another"]}),
        ({"command": "wsl.exe", "args": ["x"]}, {"command": "wsl.exe", "args": ["y"]}),
    ],
)
def test_another_entry_that_reads_the_same_needs_a_new_look(wsl2, capsys, tmp_path, old, new):
    [path] = wsl2(ROAMING).files
    put(path, old)
    _, proposal = propose(capsys)
    ctx = EngineContext.production(tmp_path / "repo")
    prepared = pending.prepare_approval(ctx, proposal["id"])
    before = put(path, new)
    assert refused(pending.apply_prepared, ctx, prepared).code == "EMB-72"
    assert isinstance(refused(DesktopConfig().apply_seen, ctx, {}, prepared.preview), NotAsShown)
    assert path.read_bytes() == before
    assert pending.get(ctx, proposal["id"]).status == "pending"
    again = pending.prepare_approval(ctx, proposal["id"])
    assert pending.apply_prepared(ctx, again).status == "applied"


def test_what_the_old_entry_was_is_in_no_document(pc):
    ctx, machine = pc(ROAMING)
    put(machine.files[0], NODE)
    preview = DesktopConfig().preview(ctx, {})
    assert preview.depends and "depends" not in preview.to_dict()
    assert preview.depends not in text_of(preview)


def test_already_done_names_the_folders_nobody_looked_at(wsl2, capsys):
    machine = wsl2(STORE, unseen=[SERVER])
    _, proposal = propose(capsys)
    assert command.main(["approve", proposal["id"]]) == 0
    capsys.readouterr()

    assert command.main(["propose", "desktop-config", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["proposal"]["status"] == "applied"
    assert any(SERVER in line for line in document["left_out"])

    assert command.main(["propose", "desktop-config"]) == 0
    said = "".join(capsys.readouterr().out.split())
    assert "Alreadydone" in said and SERVER in said and '"command":"wsl.exe"' in said
    assert servers(machine.files[0])[KEY]["command"] == "wsl.exe"


def test_already_done_at_the_approval_names_them_too(wsl2, capsys):
    machine = wsl2(STORE, unseen=[SERVER])
    _, proposal = propose(capsys)
    ctx = EngineContext.production(Path("/emb"))
    done = windows_claude.desktop_entry(command.cli._repo_root(), HERE)
    put(machine.files[0], done)
    assert command.main(["approve", proposal["id"]]) == 0
    assert SERVER in "".join(capsys.readouterr().out.split())
    assert pending.get(ctx, proposal["id"]).result == pending.ALREADY_DONE


def test_already_done_says_no_more_when_everything_was_looked_at(wsl2, capsys):
    wsl2(ROAMING)
    _, proposal = propose(capsys)
    command.main(["approve", proposal["id"]])
    capsys.readouterr()
    command.main(["propose", "desktop-config", "--json"])
    assert "left_out" not in json.loads(capsys.readouterr().out)
