"""Tests for what the debug bundle hides about the person: their home folder and account name.

The names here are canaries. The account lookup is stubbed by `ctx_factory`, so nothing
depends on who runs the tests.
"""

import time
from types import SimpleNamespace

import pytest

from installer.engine import personal
from installer.windows_side import NOT_ON_A_DRIVE

JANE = personal.Person(homes=("/Users/canaryjane",), names=("canaryjane",))


STAYS = None  # the line has to come out as it went in
ELSEWHERE = f"{NOT_ON_A_DRIVE}, so I didn't look there"

CASES = [
    # The person's own home folder and account name.
    ("/Users/canaryjane", "~"),
    ("cd /Users/canaryjane/embeddington.", "cd ~/embeddington."),
    ("PATH=/usr/bin:/Users/canaryjane/bin", "PATH=/usr/bin:~/bin"),
    ("file:///Users/canaryjane/x", "file://~/x"),
    ("crontab: no crontab for canaryjane", "crontab: no crontab for <user>"),
    ("Canaryjane@host canaryjane_backup", "<user>@host <user>_backup"),
    # A runtime's own view of the same folder, and a reason cut in the middle of a path.
    ("/host_mnt/Users/canaryjane/x", "/host_mnt/Users/<user>/x"),
    ("couldn't open /Users/canaryj…", "couldn't open /Users/<user>"),
    ("/Users/Shared/x", STAYS),
    ("/github/home/.local/bin", STAYS),
    ("canaryjanet and xcanaryjane", STAYS),  # longer words, not the account name
    ("~/embeddington", STAYS),
    ("/usr/local/bin/docker", STAYS),
    # Someone else's home on the same computer, and names in Windows with a space.
    ("/home/otherperson/x /Users/other/y", "/home/<user>/x /Users/<user>/y"),
    (r"C:\Users\other\x /mnt/c/Users/other/x", r"C:\Users\<user>\x /mnt/c/Users/<user>/x"),
    (
        r"C:\Users\José O'Neil\AppData and /mnt/c/Users/José O'Neil/x",
        r"C:\Users\<user>\AppData and /mnt/c/Users/<user>/x",
    ),
    ("c:/users/José O'Neil/x", "c:/users/<user>/x"),
    (r'"D:\\Users\\José O' "'" r'Neil\\x"', r'"D:\\Users\\<user>\\x"'),
    (r"\\?\C:\Users\Anna B\x", r"\\?\C:\Users\<user>\x"),
    (r'"C:\\tools\\claude.exe"', STAYS),
    # Another account, in our own words only.
    ("Debian, user anna, /home/anna/emb", "Debian, user <user>, /home/<user>/emb"),
    ("Debian, user al, another program", "Debian, user <user>, another program"),
    ("wsl.exe -d Debian -u al --cd / --exec", "wsl.exe -d Debian -u <user> --cd / --exec"),
    ('["-d", "Debian", "-u", "al", "--cd"]', '["-d", "Debian", "-u", "<user>", "--cd"]'),
    ("the user has, as said, no access", STAYS),
    ("the container runs as user root, which is fine", STAYS),
    ("Debian, user root, /srv/emb", STAYS),
    ("no user named, /srv/emb", STAYS),
    # Our sentence about a folder that wasn't looked at: whatever the path looks like.
    (rf"\\files\anna\Claude {ELSEWHERE}", rf"\\<network folder> {ELSEWHERE}"),
    (rf"\\files\homes\Smith, Anna\Claude {ELSEWHERE}", rf"\\<network folder> {ELSEWHERE}"),
    (rf"\\files\homes\Smith, Anna {ELSEWHERE}", rf"\\<network folder> {ELSEWHERE}"),
    (rf"H:\anna\AppData\Roaming\Claude {ELSEWHERE}", f"<network folder> {ELSEWHERE}"),
    (rf"H:\Smith, [A]; B\Claude {ELSEWHERE}", f"<network folder> {ELSEWHERE}"),
    (rf"//files/anna/Claude {ELSEWHERE}", f"//<network folder> {ELSEWHERE}"),
    (
        rf"installed; H:\a\x {ELSEWHERE}; \\f\b, c\x {ELSEWHERE}.",
        rf"installed; <network folder> {ELSEWHERE}; \\<network folder> {ELSEWHERE}.",
    ),
    (
        rf"C:\tools\x isn't valid JSON; \\files\b\x {ELSEWHERE}",
        rf"C:\tools\x isn't valid JSON; \\<network folder> {ELSEWHERE}",
    ),
    (rf'"H:\\anna\\Claude {ELSEWHERE}"', f'"<network folder> {ELSEWHERE}"'),
    (rf'"\\\\files\\Smith, Anna\\x {ELSEWHERE}"', rf'"\\\\<network folder> {ELSEWHERE}"'),
    (
        "H:\\anna\\x isn't on a\n  drive of this PC",
        "<network folder> isn't on a\n  drive of this PC",
    ),
    (rf"The folder {ELSEWHERE}", STAYS),
    # Any other network path.
    (r"\\files\anna\Claude", r"\\<network folder>"),
    (r"\\files\Anna B\My Claude isn't valid JSON", r"\\<network folder> isn't valid JSON"),
    (r'"\\\\files\\anna\\Claude", 1', r'"\\\\<network folder>", 1'),
    (
        r'"\\\\files\\anna\\x isn' "'" r't valid", 1',
        r'"\\\\<network folder> isn' "'" r't valid", 1',
    ),
    (r"\\?\UNC\files\anna\Claude", r"\\<network folder>"),
    (r'"\\\\?\\UNC\\files\\anna"', r'"\\\\<network folder>"'),
    (r"\\10.0.0.7\c$\Users\Anna B\x", r"\\<network folder>"),
    (r"\\files\Smith, Anna; B=1 + [x]\Claude", r"\\<network folder>"),
    (r'{"a": "\\\\files\\Smith, Anna; B=1 + [x]"}', r'{"a": "\\\\<network folder>"}'),
    (r"\\files\Smith, Anna\ ", r"\\<network folder>"),
    (r"\\host@SSL\DavWWWRoot\anna\Claude", r"\\<network folder>"),
    (r'"\\\\host@SSL\\DavWWWRoot\\anna"', r'"\\\\<network folder>"'),
    (r"\\host@8443\share\anna", r"\\<network folder>"),
    (r'"\\\\host@SSL@8443\\share\\anna"', r'"\\\\<network folder>"'),
    (r"\\files/anna/Claude", r"\\<network folder>"),
    (r'"\\\\files/anna/Claude"', r'"\\\\<network folder>"'),
    (r'"read\n\\\\files\\anna\\x"', r'"read\n\\\\<network folder>"'),
    # A closing quote ends it, so the rest of a traceback's line stays.
    (
        r"OSError: '\\\\files\\anna\\x' while reading settings (EMB-72)",
        r"OSError: '\\\\<network folder>' while reading settings (EMB-72)",
    ),
    (r"'\\files\Anna O'Neil\x' is broken", r"'\\<network folder>' is broken"),
    (r'File "\\files\anna\x.py", line 7', r'File "\\<network folder>", line 7'),
    (r'"see \"\\\\files\\anna\\x\" there"', r'"see \"\\\\<network folder>\" there"'),
    # What only looks like one.
    (r"bad escape \\d\w at position 3", STAYS),
    (r'"\\d\\w"', STAYS),
    (r"re.compile('\\d+\\w+')", STAYS),
    (r"line 1\\nnext\tcol", STAYS),
    (r"C:\\tools\claude.exe failed", STAYS),
    (r'"one\\ntwo\\nthree"', STAYS),
    (r"\\.\pipe\docker_engine", STAYS),
    ("https://files/anna/Claude", STAYS),
    ("//files/anna/Claude", STAYS),  # it could be a comment, or a path with a doubled slash
    ("// see srv/emb//data/x", STAYS),
    # Another WSL system says where things are: only the home's name goes.
    (r"\\wsl.localhost\Debian\home\anna\emb", r"\\wsl.localhost\Debian\home\<user>\emb"),
    (r"\\wsl.localhost/Debian/home/anna/emb", r"\\wsl.localhost/Debian/home/<user>/emb"),
    (r"\\wsl$\Debian\home\anna", r"\\wsl$\Debian\home\<user>"),
    (
        r'"\\\\wsl.localhost\\Debian\\home\\anna\\emb"',
        r'"\\\\wsl.localhost\\Debian\\home\\<user>\\emb"',
    ),
    (
        r"\\?\UNC\wsl.localhost\Debian\home\anna\x",
        r"\\?\UNC\wsl.localhost\Debian\home\<user>\x",
    ),
    (r"\\wsl.localhost\Debian\srv\emb", STAYS),
]


@pytest.mark.parametrize("text, shown", CASES)
def test_what_is_hidden_and_what_stays(text, shown):
    shown = text if shown is STAYS else shown
    assert personal.hide(text, JANE) == shown
    assert personal.hide(shown, JANE) == shown


# A good pattern takes well under half a second for each of these. One whose time grows with the
# square of the length takes 15 seconds or more, so a busy machine can't blur the difference.
SECONDS = 4


def seconds(text):
    start = time.process_time()
    personal.hide(text, JANE)
    return time.process_time() - start


@pytest.mark.parametrize("end", ["", f" {ELSEWHERE}"], ids=["alone", "sentence"])
@pytest.mark.parametrize("quote", ["", "'", '"'])
@pytest.mark.parametrize(
    "line",
    [
        "\\" * 1_000_000,
        "\\" * 1_000_001,
        r"\\files" + "\\" + "a" * 1_000_000,
        r"\\files" + "\\" + "a b, " * 200_000,
        r"\\files" + "\\" + " " * 1_000_000,
        r"\\files\a" + r"\a" * 500_000,
        "H:\\" + "a b, " * 200_000,
    ],
    ids=["even", "odd", "long name", "long name with commas", "spaces", "deep", "drive"],
)
def test_time_for_a_line_of_a_megabyte(line, quote, end):
    assert seconds(quote + line + end) < SECONDS


# For each pattern in `hide`, what can begin a match again and again on one line.
PIECES = [
    # the sentence about a folder that wasn't looked at
    "(//a", r"=\\a", r"\r//", r"\n\\a", "'//a", " //a", "H:\\a", f" {NOT_ON_A_DRIVE}",
    " isn't on a", "\n ", " \n", " \r\n ",
    # a network path
    r"(\\ab\a", r"'\\ab\a", r'"\\ab\a', r"\\ab\a'b", r"=\\ab/a", r" \\ab@a", r"\\?\UNC\ab",
    " isn't",
    # another WSL system
    r"(\\wsl$\a", r"\\wsl$\a\home\a", r"\\wsl$\a\mnt\c\Users\a b",
    # an account in our own words
    ", user a", ", user a, ", "-u a ", '-u", ', "-u\\",
    # homes, and the account's own name
    r"C:\Users\a", "/mnt/c/Users/a b", "/home/a", "/Users/", "/Users/canaryjane", "canaryjane",
    "\n", " ", "\\", "/", "a",
]  # fmt: skip


@pytest.mark.parametrize("end", ["", f" {ELSEWHERE}"], ids=["alone", "sentence"])
@pytest.mark.parametrize("piece", PIECES)
def test_time_for_a_piece_repeated_on_one_line(piece, end):
    assert seconds(piece * (100_000 // len(piece)) + end) < SECONDS


@pytest.mark.parametrize("end", ["\n", " \n", "\r\n", " \r\n", " \n    "])
@pytest.mark.parametrize("before", range(len(NOT_ON_A_DRIVE.split())))
def test_a_sentence_that_a_log_wrapped_hides_the_folder_too(before, end):
    """Whoever wraps a line may leave the blank in front of its end."""
    words = NOT_ON_A_DRIVE.split()
    said = "".join((end if at == before else " ") + word for at, word in enumerate(words))
    assert personal.hide(f"H:\\canary anna\\Claude{said}", JANE) == f"<network folder>{said}"


@pytest.mark.parametrize("start", ["H:", r"\\files", r"\\?\UNC\files"])
def test_a_path_of_any_length_goes_as_a_whole(start):
    text = f"installed; {start}\\anna" + r"\Smith, Anna" * 5_000 + f" {ELSEWHERE}"
    lead = "" if start == "H:" else "\\\\"
    assert personal.hide(text, JANE) == f"installed; {lead}<network folder> {ELSEWHERE}"


def test_a_home_that_starts_another_path_is_not_cut_in_the_middle():
    person = personal.Person(homes=("/srv/jan",), names=())
    assert personal.hide("/srv/janet/x /srv/jan/x /srv/jan", person) == "/srv/janet/x ~/x ~"


def test_hiding_twice_changes_nothing():
    text = "/Users/canaryjane/x for canaryjane in /home/other"
    once = personal.hide(text, JANE)
    assert personal.hide(once, JANE) == once


def test_the_person_is_read_from_the_context_and_the_account(ctx_factory, monkeypatch):
    """HOME can point somewhere else than the account's own home: both are hidden."""
    ctx = ctx_factory(env={"USER": "canarylogin"})
    account = SimpleNamespace(pw_name="canaryjane", pw_dir="/Users/canaryjane")
    monkeypatch.setattr("pwd.getpwuid", lambda _uid: account)
    monkeypatch.setattr(personal, "_account", personal._read_account)  # the real lookup
    person = personal.person(ctx)
    assert "/Users/canaryjane" in person.homes and str(ctx.home) in person.homes
    assert set(person.names) == {"canaryjane", "canarylogin"}


@pytest.mark.parametrize("name", ["root", "admin", "ubuntu", "runner", "claude", "arango", "al"])
def test_a_name_that_is_nobodys_or_too_short_is_not_searched_for(ctx_factory, name):
    """Hiding every "root" would hide Arango's user, and hiding "al" tells nobody anything."""
    assert personal.person(ctx_factory(env={"USER": name})).names == ()


def test_the_root_folder_is_never_a_home(ctx_factory):
    assert "/" not in personal.person(ctx_factory(env={"HOME": "/"})).homes
