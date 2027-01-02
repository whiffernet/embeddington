"""Tests for what the debug bundle hides about the person: their home folder and account name.

The names here are canaries. The account lookup is stubbed by `ctx_factory`, so nothing
depends on who runs the tests.
"""

from types import SimpleNamespace

import pytest

from installer.engine import personal

JANE = personal.Person(homes=("/Users/canaryjane",), names=("canaryjane",))


@pytest.mark.parametrize(
    "text, shown",
    [
        ("/Users/canaryjane", "~"),
        ("cd /Users/canaryjane/embeddington.", "cd ~/embeddington."),
        ("PATH=/usr/bin:/Users/canaryjane/bin", "PATH=/usr/bin:~/bin"),
        ("file:///Users/canaryjane/x", "file://~/x"),
        ("crontab: no crontab for canaryjane", "crontab: no crontab for <user>"),
        ("Canaryjane@host canaryjane_backup", "<user>@host <user>_backup"),
        # A runtime's own view of the same folder, and a reason cut in the middle of a path.
        ("/host_mnt/Users/canaryjane/x", "/host_mnt/Users/<user>/x"),
        ("couldn't open /Users/canaryj…", "couldn't open /Users/<user>"),
        # Someone else's home on the same computer.
        ("/home/otherperson/x /Users/other/y", "/home/<user>/x /Users/<user>/y"),
        ("C:\\Users\\other\\x /mnt/c/Users/other/x", "C:\\Users\\<user>\\x /mnt/c/Users/<user>/x"),
    ],
)
def test_the_home_folder_and_the_account_name_are_hidden(text, shown):
    assert personal.hide(text, JANE) == shown


@pytest.mark.parametrize(
    "text",
    [
        "/Users/Shared/x",
        "/github/home/.local/bin",
        "canaryjanet and xcanaryjane",  # longer words, not the account name
        "~/embeddington",
        "/usr/local/bin/docker",
    ],
)
def test_what_names_nobody_is_left_alone(text):
    assert personal.hide(text, JANE) == text


@pytest.mark.parametrize(
    "text, shown",
    [
        (
            "C:\\Users\\José O'Neil\\AppData and /mnt/c/Users/José O'Neil/x",
            "C:\\Users\\<user>\\AppData and /mnt/c/Users/<user>/x",
        ),
        ("c:/users/José O'Neil/x", "c:/users/<user>/x"),
        ('"D:\\\\Users\\\\José O\'Neil\\\\x"', '"D:\\\\Users\\\\<user>\\\\x"'),
    ],
)
def test_a_windows_name_with_a_space_is_hidden(text, shown):
    assert personal.hide(text, JANE) == shown
    assert personal.hide(shown, JANE) == shown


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
