"""windows_claude.py: the entries of both Claudes in Windows. Windows itself is played."""

import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

import pytest

from installer import runner, windows_claude
from installer.errors import SetupError
from installer.runner import RunResult, TimeoutExpired
from installer.windows_claude import (
    ABSENT,
    OTHER,
    OURS,
    UNREADABLE,
    Entry,
    by_hand,
    code_entry,
    connect_code,
    desktop_configs,
    desktop_entry,
    judge,
    remove_code,
    remove_desktop,
    words,
)
from installer.windows_side import Facts, Place, Seen

HERE = Place("Ubuntu-24.04", "me")
NAME = "embeddington-local"
PROFILE = r"C:\Users\José O'Neil"
CANARY = "sk-canary-4711"
US = ["-d", "Ubuntu-24.04", "-u", "me"]
HOW = {"env": {}, "home": "/home/me"}


@pytest.fixture
def clone(tmp_path):
    """This install's folder, with a space in its name."""
    folder = tmp_path / "my stuff" / "embeddington"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def another(tmp_path):
    """Another install of the same person, which is still there."""
    folder = tmp_path / "another"
    folder.mkdir()
    return folder


def spec(folder, *, distro="Ubuntu-24.04", user="me", command="wsl.exe", drop=None):
    """An entry as Claude Code keeps it. ``drop`` leaves out an option and its value."""
    args = words(Path(folder), Place(distro, user), **HOW)[1:]
    if drop:
        at = args.index(drop)
        del args[at : at + 2]
    return {"type": "stdio", "command": command, "args": args, "env": {}}


class Pc:
    r"""A `run` that plays `wslpath` and Windows' claude.exe, which keeps a real settings file.

    Attributes:
        folder: Where Linux finds the person's folder in Windows.
        calls: What was started, as (argv, keywords).
        broken: How many `mcp add` do nothing, though they exit with 0.
        ends: What each claude.exe ends in instead, when set: an error, or a RunResult.
        conf: The folder that `.config.json` counts in.
    """

    def __init__(self, tmp_path, entry=None, *, script=False, broken=0, ends=None, config=None):
        self.folder = tmp_path / "c" / "José O'Neil"
        self.folder.mkdir(parents=True)
        self.drives = {PROFILE: self.folder, r"C:\bin": tmp_path / "c" / "bin"}
        self.conf, self.plain = self.folder / ".claude", self.folder / ".claude.json"
        if config:
            self.drives[config] = self.conf = tmp_path / "c" / "conf"
            self.conf.mkdir()
            self.plain = self.conf / ".claude.json"
        self.calls, self.broken, self.ends = [], broken, ends
        facts = Facts(
            profile=PROFILE,
            roaming=rf"{PROFILE}\AppData\Roaming",
            local=rf"{PROFILE}\AppData\Local",
            claude=None if script else r"C:\bin\claude.exe",
            claude_script=r"C:\bin\claude.cmd" if script else None,
            claude_config=config,
            desktop_dirs=(),
        )
        self.seen = Seen("there", facts, HERE)
        if entry is not None:
            self.write({"mcpServers": {"other": {"command": CANARY}, NAME: entry}})

    @property
    def settings(self):
        """The file that Claude Code 2.1.358 uses: `.config.json` where there is one."""
        newer = self.conf / ".config.json"
        return newer if newer.is_file() else self.plain

    def write(self, settings):
        self.settings.write_text(json.dumps(settings), encoding="utf-8")

    @property
    def servers(self):
        if not self.settings.exists():
            return {}
        return json.loads(self.settings.read_text("utf-8-sig")).get("mcpServers", {})

    def __call__(self, cmd, **how):
        self.calls.append((list(cmd), how))
        if cmd[0] == "wslpath":
            assert cmd[1] == "-u"
            folder, _, name = cmd[2].rpartition("\\")
            found = self.drives.get(cmd[2]) or self.drives.get(folder, Path("/no")) / name
            known = cmd[2] in self.drives or folder in self.drives
            return RunResult(0, f"{found}\n", "") if known else RunResult(1, "", "wslpath: no")
        assert cmd[0] == str(self.drives[r"C:\bin"] / "claude.exe") and cmd[1] == "mcp"
        if isinstance(self.ends, RunResult):
            return self.ends
        if self.ends:
            raise self.ends
        servers = self.servers
        if cmd[2] == "remove":
            assert cmd[3:] == [NAME, "-s", "user"]
            if servers.pop(NAME, None) is None:
                return RunResult(1, "", "No user-scoped MCP server found")
        else:
            assert cmd[2:7] == ["add", NAME, "--scope", "user", "--"]
            if NAME in servers:
                return RunResult(1, "", "already exists")
            if self.broken:
                self.broken -= 1
                return RunResult(0, "Added", "")
            servers[NAME] = {"type": "stdio", "command": cmd[7], "args": cmd[8:], "env": {}}
        self.write({"mcpServers": servers})
        return RunResult(0, "", "")

    def verbs(self):
        """What claude.exe was asked for: "remove" and "add", in order."""
        return [cmd[2] for cmd, _ in self.calls if cmd[0] != "wslpath"]


# --- what Claude starts, and whose an entry is ---------------------------------------------


def test_the_words():
    folder = Path("/home/me/my stuff")
    assert words(folder, Place("Ubuntu-24.04", "me"), env={}, home="/home/me") == [
        "wsl.exe", "-d", "Ubuntu-24.04", "-u", "me", "--cd", "/", "--exec", "/usr/bin/env",
        "EMBEDDINGTON_LIMITED_MODE=1", "EMBEDDINGTON_STARTUP_DEADLINE=5",
        "/home/me/my stuff/.mcp-venv/bin/python",
        "/home/me/my stuff/mcp/server.py",
    ]  # fmt: skip


def test_the_words_name_a_state_folder_of_ones_own():
    got = words(Path("/emb"), HERE, env={"EMBEDDINGTON_HOME": "/my data"}, home="/home/me")
    assert got[9:12] == [
        "EMBEDDINGTON_LIMITED_MODE=1",
        "EMBEDDINGTON_STARTUP_DEADLINE=5",
        "EMBEDDINGTON_HOME=/my data",
    ]


@pytest.mark.parametrize(
    "change, whose",
    [
        ({}, OURS),
        ({"folder": "/gone"}, OURS),
        ({"distro": "ubuntu-24.04"}, OURS),
        ({"command": r"C:\Windows\System32\WSL.exe"}, OURS),
        ({"distro": "Debian"}, OTHER),
        ({"distro": "Debian", "folder": "/gone"}, OTHER),
        ({"user": "anna"}, OTHER),
        ({"user": "Me"}, OTHER),  # Linux tells them apart
        ({"folder": "another"}, OTHER),
        ({"drop": "-d"}, OTHER),
        ({"drop": "-u"}, OTHER),
        ({"command": "node"}, OTHER),
    ],
)
def test_whose_an_entry_is(clone, another, change, whose):
    folder = {"another": another}.get(change.get("folder"), change.get("folder", clone))
    kept = spec(folder, **{key: value for key, value in change.items() if key != "folder"})
    entry = judge(kept, clone, HERE, **HOW)
    assert entry.whose == whose and entry.right is (change == {}) and entry.says


def test_nothing_is_absent_and_says_nothing(clone):
    assert judge(None, clone, HERE, **HOW) == Entry(ABSENT, False, "")


def test_long_options_are_read_too(clone):
    args = ["--distribution", "Ubuntu-24.04", "--user", "me", "-e", "python3"]
    kept = {"command": "wsl.exe", "args": [*args, str(clone / "mcp" / "server.py")]}
    entry = judge(kept, clone, HERE, **HOW)
    assert (entry.whose, entry.right) == (OURS, False)


def test_an_entry_is_ours_through_a_link_but_not_right(clone, tmp_path):
    (tmp_path / "link").symlink_to(clone)
    entry = judge(spec(tmp_path / "link"), clone, HERE, **HOW)
    assert (entry.whose, entry.right) == (OURS, False)


def test_one_from_before_a_new_state_folder_is_ours_but_not_right(clone):
    entry = judge(spec(clone), clone, HERE, env={"EMBEDDINGTON_HOME": "/my data"}, home="/home/me")
    assert (entry.whose, entry.right) == (OURS, False)


def test_an_entry_is_described_for_a_person(clone, another):
    kept = spec(another, distro="Ubuntu-22.04")
    assert judge(kept, clone, HERE, **HOW).says == f"Ubuntu-22.04, user me, {another}"


def test_an_entry_without_a_system_still_has_a_description(clone):
    assert "no system named" in judge(spec(clone, drop="-d"), clone, HERE, **HOW).says
    assert "no user named" in judge(spec(clone, drop="-u"), clone, HERE, **HOW).says
    assert judge(spec(clone, command="node"), clone, HERE, **HOW).says == "another program"


@pytest.mark.parametrize(
    "kept",
    [
        {"command": "node", "args": [CANARY], "env": {"TOKEN": CANARY}},
        {"command": f"C:\\{CANARY}.exe"},
        {"type": "http", "url": f"https://{CANARY}"},
        {"command": "wsl.exe", "args": [*US, "--exec", CANARY]},
        {"command": "wsl.exe", "args": [*US, CANARY]},
        {"command": "wsl.exe", "args": [*US, "--exec", "python3", "mcp/server.py"]},
        {"command": "wsl.exe", "args": CANARY},
        {"command": "wsl.exe", "args": [1, CANARY]},
        {"command": "wsl.exe", "args": ["-d"]},
        {"command": ["wsl.exe"]},
        CANARY,
        [],
    ],
)
def test_what_isnt_our_server_is_somebody_elses_and_stays_hidden(clone, kept):
    entry = judge(kept, clone, HERE, **HOW)
    assert (entry.whose, entry.right) == (OTHER, False)
    assert "another program" in entry.says and CANARY not in entry.says


# --- reading Claude Code's settings --------------------------------------------------------


def test_settings_with_a_byte_order_mark_are_read(tmp_path, clone):
    pc = Pc(tmp_path)
    text = json.dumps({"mcpServers": {NAME: spec(clone)}})
    pc.settings.write_bytes(b"\xef\xbb\xbf" + text.encode())
    assert code_entry(pc, pc.seen, clone, **HOW).right


def test_the_folder_that_windows_names_for_claudes_settings_counts(tmp_path, clone):
    pc = Pc(tmp_path, spec(clone), config=r"D:\my conf")
    assert not (pc.folder / ".claude.json").exists()
    assert code_entry(pc, pc.seen, clone, **HOW).right


def with_config_json(pc, entry):
    """Give Claude Code a `.config.json` with ``entry``, beside what `.claude.json` has."""
    pc.conf.mkdir(exist_ok=True)
    (pc.conf / ".config.json").write_text(
        json.dumps({"mcpServers": {NAME: entry} if entry else {}})
    )


CONFIGS = pytest.mark.parametrize("config", [None, r"D:\my conf"], ids=["profile", "own folder"])


@CONFIGS
def test_a_config_json_is_the_file_that_counts(tmp_path, clone, config):
    """Claude Code then neither reads nor writes `.claude.json`."""
    pc = Pc(tmp_path, spec(clone), config=config)
    with_config_json(pc, spec(clone, distro="Debian"))
    assert code_entry(pc, pc.seen, clone, **HOW).whose == OTHER
    assert connect_code(pc, pc.seen, clone, **HOW) == "other"
    assert remove_code(pc, pc.seen, clone, **HOW) is True
    assert pc.verbs() == [] and pc.servers == {NAME: spec(clone, distro="Debian")}
    assert connect_code(pc, pc.seen, clone, replace=True, **HOW) == "registered"
    assert pc.servers == {NAME: spec(clone)}


@CONFIGS
def test_ours_goes_from_the_file_that_counts(tmp_path, clone, config):
    pc = Pc(tmp_path, config=config)
    with_config_json(pc, None)
    assert code_entry(pc, pc.seen, clone, **HOW) == Entry(ABSENT, False, "")
    assert connect_code(pc, pc.seen, clone, **HOW) == "registered"
    assert pc.servers == {NAME: spec(clone)} and not pc.plain.exists()
    assert remove_code(pc, pc.seen, clone, **HOW) is True and pc.servers == {}


def test_a_config_json_elsewhere_doesnt_count(tmp_path, clone):
    """With CLAUDE_CONFIG_DIR, Claude Code doesn't look into the profile's `.claude`."""
    pc = Pc(tmp_path, spec(clone), config=r"D:\my conf")
    (pc.folder / ".claude").mkdir()
    (pc.folder / ".claude" / ".config.json").write_text("{")
    assert code_entry(pc, pc.seen, clone, **HOW).right


@pytest.mark.parametrize("how", ["broken", "a link to nowhere", "in a link to nowhere"])
def test_a_config_json_that_cannot_be_read_stops_everything(tmp_path, clone, how):
    """A link that leads nowhere in Linux can lead somewhere in Windows."""
    pc = Pc(tmp_path, spec("/gone"))
    if how == "in a link to nowhere":
        pc.conf.symlink_to(tmp_path / "nowhere")
    else:
        with_config_json(pc, None)
        (pc.conf / ".config.json").unlink()
        if how == "broken":
            (pc.conf / ".config.json").write_text("{")
        else:
            (pc.conf / ".config.json").symlink_to(tmp_path / "nowhere")
    says = rf"{PROFILE}\.claude\.config.json can't be read"
    assert code_entry(pc, pc.seen, clone, **HOW) == Entry(UNREADABLE, False, says)
    assert connect_code(pc, pc.seen, clone, replace=True, **HOW) == "failed"
    assert remove_code(pc, pc.seen, clone, **HOW) is False and pc.verbs() == []


@pytest.mark.parametrize("text", [None, "{}", '{"mcpServers": {}}', '{"mcpServers": null}'])
def test_without_an_entry_it_is_absent(tmp_path, clone, text):
    pc = Pc(tmp_path)
    if text:
        pc.settings.write_text(text)
    assert code_entry(pc, pc.seen, clone, **HOW) == Entry(ABSENT, False, "")


@pytest.mark.parametrize("bad", [b"{", b"[]", b'{"mcpServers": []}', b"\xff\xfe{", b"", "folder"])
def test_settings_that_cannot_be_read_are_named_and_never_written(tmp_path, clone, bad):
    pc = Pc(tmp_path)
    if bad == "folder":
        pc.settings.mkdir()
    else:
        pc.settings.write_bytes(bad)
    entry = code_entry(pc, pc.seen, clone, **HOW)
    assert (entry.whose, entry.right) == (UNREADABLE, False)
    assert entry.says == rf"{PROFILE}\.claude.json can't be read"
    assert connect_code(pc, pc.seen, clone, replace=True, **HOW) == "failed"
    assert remove_code(pc, pc.seen, clone, **HOW) is False
    assert pc.verbs() == []


def test_a_folder_linux_cannot_see_isnt_an_absent_entry(tmp_path, clone):
    """Such as one on a server, or on a drive that isn't mounted in Linux."""
    pc = Pc(tmp_path)
    del pc.drives[PROFILE]
    assert code_entry(pc, pc.seen, clone, **HOW).whose == UNREADABLE
    pc.drives[PROFILE] = tmp_path / "not mounted"
    assert code_entry(pc, pc.seen, clone, **HOW).whose == UNREADABLE


@pytest.mark.parametrize(
    "state, whose, gone",
    [("unknown", UNREADABLE, False), ("no-windows", UNREADABLE, False), ("not-wsl2", ABSENT, True)],
)
def test_without_facts_nothing_is_run_and_silence_isnt_absence(clone, state, whose, gone):
    def run(*_args, **_how):
        raise AssertionError("nothing to run")

    seen = Seen(state, None, None)
    entry = code_entry(run, seen, clone, **HOW)
    assert entry.whose == whose and bool(entry.says) is (whose == UNREADABLE)
    assert connect_code(run, seen, clone, replace=True, **HOW) == "failed"
    assert remove_code(run, seen, clone, **HOW) is gone


# --- connecting ----------------------------------------------------------------------------


def test_connecting_goes_through_windows_claude_and_keeps_the_rest(tmp_path, clone):
    pc = Pc(tmp_path, spec("/gone"))
    assert connect_code(pc, pc.seen, clone, **HOW) == "registered"
    assert pc.verbs() == ["remove", "add"]
    assert pc.servers == {"other": {"command": CANARY}, NAME: spec(clone)}
    for cmd, how in pc.calls:
        if cmd[0] != "wslpath":
            assert how["stdin_devnull"] is how["own_session"] is True
            assert (how["timeout"], how["cwd"]) == (120, pc.folder)
            assert how["errors"] == "replace"  # Windows can write in a code page of its own


def test_one_that_is_right_is_left_alone(tmp_path, clone):
    pc = Pc(tmp_path, spec(clone))
    assert connect_code(pc, pc.seen, clone, **HOW) == "registered" and pc.verbs() == []


def test_the_first_entry_makes_the_file(tmp_path, clone):
    pc = Pc(tmp_path)
    assert connect_code(pc, pc.seen, clone, **HOW) == "registered"
    assert pc.verbs() == ["add"] and pc.servers == {NAME: spec(clone)}


def test_an_entry_that_came_after_the_look_survives(tmp_path, clone):
    """`mcp add` refuses a name that exists, so only what was read is ever removed."""
    pc, theirs = Pc(tmp_path), spec(clone, distro="Debian")

    def run(cmd, **how):
        if cmd[0] != "wslpath" and not pc.verbs():
            pc.write({"mcpServers": {NAME: theirs}})
        return pc(cmd, **how)

    assert connect_code(run, pc.seen, clone, **HOW) == "failed"
    assert pc.verbs() == ["add"] and pc.servers == {NAME: theirs}


def test_connecting_never_replaces_somebody_elses_by_itself(tmp_path, clone):
    pc = Pc(tmp_path, spec(clone, distro="Debian"))
    assert connect_code(pc, pc.seen, clone, **HOW) == "other" and pc.verbs() == []
    assert connect_code(pc, pc.seen, clone, replace=True, **HOW) == "registered"
    assert pc.servers[NAME] == spec(clone)


@pytest.mark.parametrize(
    "broken, came_to, verbs",
    [(1, "registered", ["remove", "add", "add"]), (9, "failed", ["remove", "add", "add"])],
)
def test_an_add_that_fails_once_is_tried_again(tmp_path, clone, broken, came_to, verbs):
    """That it exits with 0 says nothing: the file is read back."""
    pc = Pc(tmp_path, spec("/gone"), broken=broken)
    assert connect_code(pc, pc.seen, clone, **HOW) == came_to and pc.verbs() == verbs


@pytest.mark.parametrize(
    "end",
    [
        TimeoutExpired("claude.exe", 120),
        OSError(8, "Exec format error"),
        RunResult(127, "", "command not found: claude.exe"),  # so `runner.run` says it isn't there
    ],
    ids=["hangs", "cannot start", "gone"],
)
def test_a_claude_that_hangs_or_cannot_start_is_tried_once(tmp_path, clone, end):
    pc = Pc(tmp_path, spec("/gone"), ends=end)
    assert connect_code(pc, pc.seen, clone, **HOW) == "failed" and pc.verbs() == ["remove"]
    assert remove_code(pc, pc.seen, clone, **HOW) is False
    pc.plain.unlink()
    pc.calls.clear()
    assert connect_code(pc, pc.seen, clone, **HOW) == "failed" and pc.verbs() == ["add"]


def test_a_program_that_is_gone_is_noticed_with_the_real_runner(tmp_path, clone):
    pc, asked = Pc(tmp_path, spec("/gone")), []

    def run(cmd, **how):
        if cmd[0] == "wslpath":
            return pc(cmd, **how)
        asked.append(cmd[2])
        return runner.run(cmd, **how)  # nothing is at that path

    assert connect_code(run, pc.seen, clone, **HOW) == "failed" and asked == ["remove"]


@pytest.mark.parametrize("adds_first", [False, True], ids=["nothing added", "added"])
def test_an_add_that_hangs_isnt_waited_for_twice(tmp_path, clone, adds_first):
    """It can have done its work all the same, so the file is read."""
    pc = Pc(tmp_path, spec("/gone"))

    def run(cmd, **how):
        if cmd[1:3] != ["mcp", "add"]:
            return pc(cmd, **how)
        pc.broken = 0 if adds_first else 1
        pc(cmd, **how)
        raise TimeoutExpired(cmd, how["timeout"])

    came_to = "registered" if adds_first else "failed"
    assert connect_code(run, pc.seen, clone, **HOW) == came_to
    assert pc.verbs() == ["remove", "add"]


def test_an_entry_that_cannot_be_removed_isnt_added_to_twice(tmp_path, clone):
    pc = Pc(tmp_path, spec("/gone"))

    def run(cmd, **how):
        if cmd[1:3] == ["mcp", "remove"]:
            return RunResult(1, "", "locked")
        return pc(cmd, **how)

    assert connect_code(run, pc.seen, clone, **HOW) == "failed"
    assert pc.verbs() == ["add"] and pc.servers[NAME] == spec("/gone")


def test_claude_from_npm_gets_a_command_to_run(tmp_path, clone):
    pc = Pc(tmp_path, spec("/gone"), script=True)
    assert connect_code(pc, pc.seen, clone, **HOW) == "by-hand"
    assert remove_code(pc, pc.seen, clone, **HOW) is False
    assert pc.verbs() == []


# --- removing ------------------------------------------------------------------------------


def test_ours_is_removed_and_the_rest_stays(tmp_path, clone):
    pc = Pc(tmp_path, spec("/gone"))
    assert remove_code(pc, pc.seen, clone, **HOW) is True
    assert pc.verbs() == ["remove"] and pc.servers == {"other": {"command": CANARY}}


def test_another_systems_entry_survives_connecting_by_an_update_and_removing(tmp_path, clone):
    pc = Pc(tmp_path, spec(clone, distro="Debian"))
    assert connect_code(pc, pc.seen, clone, **HOW) == "other"
    assert remove_code(pc, pc.seen, clone, **HOW) is True
    assert pc.verbs() == [] and pc.servers[NAME] == spec(clone, distro="Debian")


def test_where_nothing_is_there_nothing_is_run(tmp_path, clone):
    pc = Pc(tmp_path)
    assert remove_code(pc, pc.seen, clone, **HOW) is True and pc.verbs() == []


def test_one_that_stays_is_told(tmp_path, clone, monkeypatch):
    pc = Pc(tmp_path, spec(clone))
    monkeypatch.setattr(pc, "write", lambda _settings: None)
    assert remove_code(pc, pc.seen, clone, **HOW) is False and pc.verbs() == ["remove"]


# --- the lines to run by hand --------------------------------------------------------------


def test_the_lines_for_the_command_prompt():
    first, second = by_hand(Path("/home/me/my stuff"), HERE, **HOW)
    assert first == "claude mcp remove embeddington-local -s user"
    assert second == (
        "claude mcp add embeddington-local --scope user -- wsl.exe -d Ubuntu-24.04 -u me --cd / "
        "--exec /usr/bin/env EMBEDDINGTON_LIMITED_MODE=1 EMBEDDINGTON_STARTUP_DEADLINE=5 "
        '"/home/me/my stuff/.mcp-venv/bin/python" "/home/me/my stuff/mcp/server.py"'
    )
    assert by_hand(Path("/home/me/my stuff"), HERE, remove_only=True, **HOW) == [first]


def test_the_command_prompt_doesnt_cut_a_name_in_two():
    line = by_hand(Path("/home/me/R&D"), HERE, **HOW)[1]
    assert '"/home/me/R&D/mcp/server.py"' in line


def test_without_a_place_only_the_first_line_is_known():
    assert by_hand(Path("/emb"), None, **HOW) == by_hand(Path("/emb"), HERE, remove_only=True)


def test_the_name_is_the_one_claude_code_inside_uses():
    from installer import claude_step

    assert windows_claude.NAME == claude_step.USER_SCOPE_NAME == NAME


# --- Claude Desktop's files ----------------------------------------------------------------

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
ROAMING = rf"{PROFILE}\AppData\Roaming\Claude"
STORE = rf"{PROFILE}\AppData\Local\Packages\Claude_x\LocalCache\Roaming\Claude"
FILE = "claude_desktop_config.json"
OTHER_SPEC = {"command": "npx", "env": {"TOKEN": CANARY}}


def with_desktop(tmp_path, *folders, unseen=()):
    """A `Pc` with Claude Desktop's ``folders``, and their files in Linux."""
    pc = Pc(tmp_path)
    for number, folder in enumerate(folders):
        pc.drives[folder] = tmp_path / "c" / f"desktop {number}"
        pc.drives[folder].mkdir()
    facts = replace(pc.seen.facts, desktop_dirs=folders, desktop_unseen=tuple(unseen))
    pc.seen = Seen("there", facts, HERE)
    return pc, *(pc.drives[folder] / FILE for folder in folders)


def keep(path, entry=None, **top):
    """Write Claude Desktop's file, with another server and ``entry`` in it."""
    servers = {"other": OTHER_SPEC} | ({NAME: entry} if entry is not None else {})
    path.write_text(json.dumps({**top, "mcpServers": servers}), encoding="utf-8")
    return path.read_bytes()


def entries(run, seen, clone):
    """Claude Desktop's files and our entry in each: ``(path, entry)``."""
    return [(one.path, one.entry) for one in desktop_configs(run, seen, clone, **HOW)]


def whose(pc, clone):
    return [entry.whose for _path, entry in entries(pc, pc.seen, clone)]


def files_of(run, seen, clone):
    """The files that Linux has a name for."""
    return [path for path, _entry in entries(run, seen, clone) if isinstance(path, Path)]


def test_the_entry_has_no_env(clone):
    assert desktop_entry(clone, HERE, **HOW) == {
        "command": "wsl.exe",
        "args": words(clone, HERE, **HOW)[1:],
    }


def test_each_folder_has_its_file(tmp_path, clone):
    pc, *files = with_desktop(tmp_path, ROAMING, STORE)
    assert files_of(pc, pc.seen, clone) == files and not any(path.exists() for path in files)


def test_every_file_has_its_own_entry(tmp_path, clone):
    pc, one, two = with_desktop(tmp_path, ROAMING, STORE)
    keep(one, desktop_entry(clone, HERE, **HOW))
    keep(two, spec(clone, distro="Debian"))
    [(path, first), (_, second)] = entries(pc, pc.seen, clone)
    assert path == one and first.whose == OURS and first.right
    assert second.whose == OTHER and "Debian" in second.says
    two.unlink()
    assert whose(pc, clone) == [OURS, ABSENT]


@pytest.mark.parametrize("bad", [b"{ no", b"[]", b'{"mcpServers": 1}', b"\xff\xfe{\x00}\x00"])
def test_a_file_that_cannot_be_read_is_named(tmp_path, clone, bad):
    pc, path = with_desktop(tmp_path, ROAMING)
    path.write_bytes(bad)
    [(_, entry)] = entries(pc, pc.seen, clone)
    assert entry.whose == UNREADABLE and str(path) in entry.says
    assert remove_desktop(pc, pc.seen, clone, now=NOW, **HOW) == []
    assert path.read_bytes() == bad


@pytest.mark.parametrize("how", ["no folder", "no name", "a broken link"])
def test_what_linux_cannot_see_isnt_an_absent_entry(tmp_path, clone, how):
    pc, path = with_desktop(tmp_path, ROAMING)
    if how == "no folder":
        path.parent.rmdir()
    elif how == "no name":
        del pc.drives[ROAMING]
    else:
        path.symlink_to(tmp_path / "gone")
    [(named, entry)] = entries(pc, pc.seen, clone)
    assert entry.whose == UNREADABLE and named.name == FILE and str(named) in entry.says


def test_a_folder_on_a_server_is_named_and_never_touched(tmp_path, clone):
    server = r"\\files\anna\Claude"
    pc, path = with_desktop(tmp_path, STORE, unseen=[server])
    rows = entries(pc, pc.seen, clone)
    assert [entry.whose for _, entry in rows] == [ABSENT, UNREADABLE]
    assert str(rows[1][0]) == server and server in rows[1][1].says
    assert not hasattr(rows[1][0], "open")  # so nobody can look by accident
    assert files_of(pc, pc.seen, clone) == [path]
    assert not any(server in word for cmd, _ in pc.calls for word in cmd)


@pytest.mark.parametrize("state, count", [("unknown", 1), ("no-windows", 1), ("not-wsl2", 0)])
def test_silence_is_no_missing_claude_desktop(clone, state, count):
    seen, calls = Seen(state, None, None), []
    rows = entries(calls.append, seen, clone)
    assert [entry.whose for _, entry in rows] == [UNREADABLE] * count
    assert all(entry.says and not isinstance(path, PurePosixPath) for path, entry in rows)
    assert files_of(calls.append, seen, clone) == []
    assert remove_desktop(calls.append, seen, clone, now=NOW, **HOW) == [] == calls


def test_without_claude_desktop_there_are_no_entries(tmp_path, clone):
    [pc] = with_desktop(tmp_path)
    assert entries(pc, pc.seen, clone) == []


def test_only_ours_is_removed_and_each_file_is_saved(tmp_path, clone):
    pc, one, two = with_desktop(tmp_path, ROAMING, STORE)
    before = keep(one, desktop_entry(clone, HERE, **HOW), theme="dark")
    others = keep(two, spec(clone, distro="Debian"))
    [backup] = remove_desktop(pc, pc.seen, clone, now=NOW, **HOW)
    assert backup.parent == one.parent and backup.read_bytes() == before
    assert json.loads(one.read_text()) == {"theme": "dark", "mcpServers": {"other": OTHER_SPEC}}
    assert two.read_bytes() == others
    assert remove_desktop(pc, pc.seen, clone, now=NOW, **HOW) == []


def test_a_removal_that_stops_halfway_says_what_was_done(tmp_path, clone, monkeypatch):
    pc, one, two = with_desktop(tmp_path, ROAMING, STORE)
    for path in (one, two):
        before = keep(path, desktop_entry(clone, HERE, **HOW))
    real = os.replace

    def in_use(src, dst):
        if Path(dst) == two:
            raise PermissionError("in use")
        real(src, dst)

    monkeypatch.setattr(os, "replace", in_use)
    with pytest.raises(SetupError) as exc:
        remove_desktop(pc, pc.seen, clone, now=NOW, **HOW)
    said = exc.value.friendly
    assert said.index(str(two)) < said.index("already changed") < said.rindex(str(one))
    assert two.read_bytes() == before and NAME not in json.loads(one.read_text())["mcpServers"]
    assert CANARY not in said + exc.value.fix


@pytest.mark.parametrize("how", ["a linked folder", "a linked file"])
def test_two_names_of_one_file_count_once(tmp_path, clone, how):
    pc, one, two = with_desktop(tmp_path, ROAMING, STORE)
    if how == "a linked folder":
        two.parent.rmdir()
        two.parent.symlink_to(one.parent)
    else:
        two.symlink_to(one)
    keep(one, desktop_entry(clone, HERE, **HOW))
    assert files_of(pc, pc.seen, clone) == [one] and whose(pc, clone) == [OURS]
    assert len(remove_desktop(pc, pc.seen, clone, now=NOW, **HOW)) == 1


def same_number(monkeypatch, one, two, number):
    """Linux shows two folders as ordinary ones, with ``number`` as the inode of both."""
    real = os.stat

    def stat(path, *args, **how):
        found = real(path, *args, **how)
        if Path(path) not in (one, two):
            return found
        return os.stat_result([found[0], number, *found[2:]])

    monkeypatch.setattr(os, "stat", stat)


def test_a_junction_that_looks_like_a_folder_counts_once(tmp_path, clone, monkeypatch):
    pc, one, two = with_desktop(tmp_path, ROAMING, STORE)
    same_number(monkeypatch, one.parent, two.parent, 4711)
    assert files_of(pc, pc.seen, clone) == [one]


def test_a_drive_without_inodes_keeps_two_folders_apart(tmp_path, clone, monkeypatch):
    pc, one, two = with_desktop(tmp_path, ROAMING, STORE)
    same_number(monkeypatch, one.parent, two.parent, 0)
    assert files_of(pc, pc.seen, clone) == [one, two]


def test_a_second_name_that_nothing_gave_away_is_no_failure(tmp_path, clone, monkeypatch):
    """The first write has done it for both."""
    pc, one, two = with_desktop(tmp_path, ROAMING, STORE)
    monkeypatch.setattr(windows_claude, "_identity", str)
    two.parent.rmdir()
    two.parent.symlink_to(one.parent)
    keep(one, desktop_entry(clone, HERE, **HOW))
    [backup] = remove_desktop(pc, pc.seen, clone, now=NOW, **HOW)
    assert backup.exists() and NAME not in json.loads(one.read_text())["mcpServers"]
