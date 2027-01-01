"""The shim and the shell-profile edit: idempotent, consent-gated, and touching only tmp_path."""

import io
import os
import subprocess
from datetime import datetime

import pytest
from rich.console import Console

from installer import path_shim

BLOCK = f"{path_shim.PROFILE_MARKER}\n{path_shim.PROFILE_EXPORT}\n"
NOW = datetime(2026, 12, 4, 6, 0, 0)


def console():
    return Console(file=io.StringIO(), force_terminal=False, width=400)


def offer(tmp_path, *, shell="/bin/zsh", path="/usr/bin", assume_yes=False, answers=("y",), **kw):
    it = iter(answers)
    env = {"SHELL": shell, "PATH": path, "HOME": str(tmp_path)}
    return path_shim.offer_path_entry(
        console(),
        home=tmp_path,
        env=env,
        platform=kw.get("platform", "linux"),
        assume_yes=assume_yes,
        input_fn=lambda: next(it),
        now=NOW,
    )


def test_write_shim_is_idempotent(tmp_path):
    repo = tmp_path / "clone"
    assert path_shim.write_shim(repo, tmp_path) == "written"
    shim = path_shim.shim_path(tmp_path)
    first = shim.read_text()
    assert path_shim.write_shim(repo, tmp_path) == "current"
    assert shim.read_text() == first
    assert shim.stat().st_mode & 0o777 == 0o700
    assert first.startswith(
        "#!/bin/sh\n# embeddington shim — points at the clone below; safe to delete\n"
    )
    assert first.endswith(f'exec "{repo.resolve()}/.venv/bin/embeddington" "$@"\n')
    assert path_shim.SHIM_MARKER in first


def _run_shim(tmp_path, *args):
    return subprocess.run(
        [path_shim.shim_path(tmp_path), *args], capture_output=True, text=True, timeout=10
    )


def test_the_shim_runs_the_clones_command_with_its_arguments(tmp_path):
    target = path_shim.shim_target(tmp_path / "my clone")
    target.parent.mkdir(parents=True)
    target.write_text('#!/bin/sh\nprintf "%s|" "$@"\nexit 3\n')
    target.chmod(0o755)
    path_shim.write_shim(tmp_path / "my clone", tmp_path)
    ran = _run_shim(tmp_path, "logs", "two words")
    assert (ran.returncode, ran.stdout, ran.stderr) == (3, "logs|two words|", "")


@pytest.mark.parametrize(
    "name", ['a "b"', "$HOME", "`id`", "$(id)", "back\\slash", "it's", "a\\$b"]
)
def test_the_shim_takes_a_folders_name_as_it_is(tmp_path, name):
    target = path_shim.shim_target(tmp_path / name)
    path_shim.write_shim(tmp_path / name, tmp_path)
    gone = _run_shim(tmp_path, "status")
    assert gone.returncode == 127
    first = gone.stderr.splitlines()[0]
    assert first == f"embeddington isn't in {(tmp_path / name).resolve()} any more."
    target.parent.mkdir(parents=True)
    target.write_text('#!/bin/sh\nprintf "%s|" "$@"\n')
    target.chmod(0o755)
    ran = _run_shim(tmp_path, "$HOME", 'a "b"')
    assert (ran.returncode, ran.stdout, ran.stderr) == (0, '$HOME|a "b"|', "")


def test_the_shim_says_what_to_do_when_its_folder_is_gone(tmp_path):
    path_shim.write_shim(tmp_path / "old", tmp_path)
    ran = _run_shim(tmp_path, "status")
    assert ran.returncode == 127 and ran.stdout == ""
    assert f"{(tmp_path / 'old').resolve()}" in ran.stderr
    assert "moved" in ran.stderr and "install.sh | bash" in ran.stderr


def test_write_shim_repoints_our_own_shim_at_a_moved_clone(tmp_path):
    path_shim.write_shim(tmp_path / "old", tmp_path)
    assert path_shim.write_shim(tmp_path / "new", tmp_path) == "written"
    assert str((tmp_path / "new").resolve()) in path_shim.shim_path(tmp_path).read_text()


def test_foreign_shim_is_never_overwritten(tmp_path):
    shim = path_shim.shim_path(tmp_path)
    shim.parent.mkdir(parents=True)
    shim.write_bytes(b"#!/bin/sh\necho mine\n")
    assert path_shim.write_shim(tmp_path / "clone", tmp_path) == "foreign"
    assert shim.read_bytes() == b"#!/bin/sh\necho mine\n"


def test_write_shim_leaves_no_temp_files(tmp_path):
    path_shim.write_shim(tmp_path / "clone", tmp_path)
    names = sorted(p.name for p in path_shim.shim_dir(tmp_path).iterdir())
    assert names == ["embeddington", "embeddington-setup"]


def test_embeddington_setup_gets_a_shim_too(tmp_path):
    """Much of the advice says to run embeddington-setup, so an ordinary terminal needs it."""
    target = tmp_path / "clone" / ".venv" / "bin" / "embeddington-setup"
    target.parent.mkdir(parents=True)
    target.write_text('#!/bin/sh\nprintf "setup %s" "$@"\n')
    target.chmod(0o755)
    path_shim.write_shim(tmp_path / "clone", tmp_path)
    setup = path_shim.shim_dir(tmp_path) / "embeddington-setup"
    ran = subprocess.run([setup, "--desktop"], capture_output=True, text=True, timeout=10)
    assert (ran.returncode, ran.stdout) == (0, "setup --desktop")


def test_an_install_from_before_the_second_shim_gets_it(tmp_path):
    path_shim.write_shim(tmp_path / "clone", tmp_path)
    setup = path_shim.shim_dir(tmp_path) / "embeddington-setup"
    setup.unlink()
    path_shim.write_shim(tmp_path / "clone", tmp_path)
    assert setup.exists()


def test_someone_elses_embeddington_setup_is_left_alone(tmp_path):
    setup = path_shim.shim_dir(tmp_path) / "embeddington-setup"
    setup.parent.mkdir(parents=True)
    setup.write_text("#!/bin/sh\necho mine\n")
    assert path_shim.write_shim(tmp_path / "clone", tmp_path) == "written"
    assert "mine" in setup.read_text()
    assert str(setup) not in path_shim.owned_items(tmp_path)
    path_shim.remove_shim_and_profile_block(tmp_path, now=NOW)
    assert "mine" in setup.read_text()


def test_remove_takes_both_shims(tmp_path):
    path_shim.write_shim(tmp_path / "clone", tmp_path)
    both = [str(path_shim.shim_dir(tmp_path) / n) for n in ("embeddington", "embeddington-setup")]
    assert path_shim.owned_items(tmp_path) == both
    assert path_shim.remove_shim_and_profile_block(tmp_path, now=NOW) == both
    assert list(path_shim.shim_dir(tmp_path).iterdir()) == []


def test_dir_on_path_resolves_symlinks_and_tilde(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "link").symlink_to(real)
    env = {"PATH": f"/nope{os.pathsep}{tmp_path / 'link'}", "HOME": str(tmp_path)}
    assert path_shim.dir_on_path(real, env)
    assert path_shim.dir_on_path(
        tmp_path / ".local" / "bin", {"PATH": "~/.local/bin", "HOME": str(tmp_path)}
    )
    assert not path_shim.dir_on_path(real, {"PATH": "/usr/bin", "HOME": str(tmp_path)})
    assert not path_shim.dir_on_path(real, {"HOME": str(tmp_path)})


def test_already_on_path_returns_without_prompting(tmp_path):
    bin_dir = path_shim.shim_dir(tmp_path)
    bin_dir.mkdir(parents=True)

    def boom():
        raise AssertionError("must not prompt")

    env = {"SHELL": "/bin/zsh", "PATH": str(bin_dir), "HOME": str(tmp_path)}
    got = path_shim.offer_path_entry(
        console(), home=tmp_path, env=env, platform="linux", assume_yes=False, input_fn=boom
    )
    assert got == "on-path"
    assert not (tmp_path / ".zshrc").exists()


def test_unattended_never_edits_profile(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_text("export A=1\n")
    assert offer(tmp_path, assume_yes=True) == "pending-unattended"
    assert profile.read_text() == "export A=1\n"
    assert list(tmp_path.glob("*.embeddington-bak-*")) == []


def test_profile_edit_backs_up_and_appends_marked_block(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_text("export A=1\nalias ll='ls -l'")  # no trailing newline
    assert offer(tmp_path) == "added"
    assert profile.read_text() == "export A=1\nalias ll='ls -l'\n" + BLOCK
    backup = tmp_path / ".zshrc.embeddington-bak-20261204060000"
    assert backup.read_text() == "export A=1\nalias ll='ls -l'"


def test_declined_edit_changes_nothing(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_text("x\n")
    assert offer(tmp_path, answers=("n",)) == "declined"
    assert profile.read_text() == "x\n"


def test_missing_profile_is_created_without_a_backup(tmp_path):
    assert offer(tmp_path, shell="/bin/bash") == "added"
    assert (tmp_path / ".bashrc").read_text() == BLOCK
    assert list(tmp_path.glob("*.embeddington-bak-*")) == []


def test_existing_block_is_not_duplicated(tmp_path):
    (tmp_path / ".zshrc").write_text(BLOCK)
    assert offer(tmp_path, answers=()) == "added"  # nothing to ask about
    assert (tmp_path / ".zshrc").read_text() == BLOCK


@pytest.mark.parametrize("shell", ["/usr/bin/fish", "", "/bin/tcsh"])
def test_other_shells_get_an_instruction_and_failed(tmp_path, shell):
    out = console()
    env = {"SHELL": shell, "PATH": "/usr/bin", "HOME": str(tmp_path)}
    got = path_shim.offer_path_entry(
        out, home=tmp_path, env=env, platform="linux", assume_yes=False, input_fn=lambda: "y"
    )
    assert got == "failed"
    assert ".local/bin" in out.file.getvalue()
    assert list(tmp_path.iterdir()) == []


def test_unset_shell_is_failed(tmp_path):
    env = {"PATH": "/usr/bin", "HOME": str(tmp_path)}
    got = path_shim.offer_path_entry(
        console(), home=tmp_path, env=env, platform="linux", assume_yes=False, input_fn=lambda: "y"
    )
    assert got == "failed"


def test_profile_choice_by_shell_and_platform(tmp_path):
    p = path_shim.profile_path
    assert p("zsh", tmp_path, "darwin") == tmp_path / ".zprofile"
    assert p("zsh", tmp_path, "linux") == tmp_path / ".zshrc"
    assert p("bash", tmp_path, "linux") == tmp_path / ".bashrc"
    assert p("bash", tmp_path, "darwin") == tmp_path / ".bash_profile"
    with pytest.raises(ValueError):
        p("fish", tmp_path, "linux")


def test_unwritable_profile_is_failed_with_an_instruction(tmp_path):
    (tmp_path / ".zshrc").mkdir()  # a directory where the file should be
    assert offer(tmp_path) == "failed"


def test_remove_takes_the_shim_and_only_our_block(tmp_path):
    path_shim.write_shim(tmp_path / "clone", tmp_path)
    profile = tmp_path / ".zshrc"
    before = "export A=1\n\n# keep me\nalias x=y\n"
    after = "export B=2\n"
    profile.write_text(before + BLOCK + after)
    assert path_shim.owned_items(tmp_path)
    removed = path_shim.remove_shim_and_profile_block(tmp_path, now=NOW)
    assert len(removed) == 3  # both shims and the PATH line
    assert not path_shim.shim_path(tmp_path).exists()
    assert profile.read_text() == before + after
    assert (
        tmp_path / ".zshrc.embeddington-bak-20261204060000"
    ).read_text() == before + BLOCK + after
    assert path_shim.owned_items(tmp_path) == []


def test_remove_ignores_a_marker_without_our_export_line(tmp_path):
    profile = tmp_path / ".bashrc"
    text = f"{path_shim.PROFILE_MARKER}\nexport SOMETHING_ELSE=1\n"
    profile.write_text(text)
    assert path_shim.remove_shim_and_profile_block(tmp_path, now=NOW) == []
    assert profile.read_text() == text
    assert list(tmp_path.glob("*.embeddington-bak-*")) == []


def test_remove_never_deletes_a_foreign_shim(tmp_path):
    shim = path_shim.shim_path(tmp_path)
    shim.parent.mkdir(parents=True)
    shim.write_text("#!/bin/sh\necho theirs\n")
    assert path_shim.remove_shim_and_profile_block(tmp_path, now=NOW) == []
    assert shim.read_text() == "#!/bin/sh\necho theirs\n"


# --- byte safety: profiles are appended to and stripped, never re-encoded ----------------

LATIN1 = "# café\nexport A=1\n".encode("latin-1")
BLOCK_B = BLOCK.encode()


def test_latin1_profile_gets_the_block_and_keeps_every_original_byte(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_bytes(LATIN1)
    assert offer(tmp_path) == "added"
    assert profile.read_bytes() == LATIN1 + BLOCK_B
    assert (tmp_path / ".zshrc.embeddington-bak-20261204060000").read_bytes() == LATIN1


def test_crlf_profile_keeps_its_line_endings(tmp_path):
    profile = tmp_path / ".zshrc"
    crlf = b"export A=1\r\nalias x=y\r\n"
    profile.write_bytes(crlf)
    assert offer(tmp_path) == "added"
    assert profile.read_bytes() == crlf + BLOCK_B


def test_profile_without_trailing_newline_gets_exactly_one_before_the_block(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_bytes(b"export A=1")
    assert offer(tmp_path) == "added"
    assert profile.read_bytes() == b"export A=1\n" + BLOCK_B


def test_removal_from_crlf_and_latin1_profiles_leaves_other_bytes_alone(tmp_path):
    crlf = tmp_path / ".bashrc"
    crlf_before, crlf_after = b"export A=1\r\n", b"alias x=y\r\n"
    crlf.write_bytes(
        crlf_before
        + b"# added by embeddington\r\n"
        + path_shim.PROFILE_EXPORT.encode()
        + b"\r\n"
        + crlf_after
    )
    lat = tmp_path / ".zshrc"
    lat.write_bytes(LATIN1 + BLOCK_B + "# ñ\n".encode("latin-1"))
    assert len(path_shim.remove_shim_and_profile_block(tmp_path, now=NOW)) == 2
    assert crlf.read_bytes() == crlf_before + crlf_after
    assert lat.read_bytes() == LATIN1 + "# ñ\n".encode("latin-1")


def test_removal_through_a_symlinked_profile_keeps_it_a_symlink(tmp_path):
    target = tmp_path / "dotfiles" / "zshrc"
    target.parent.mkdir()
    target.write_bytes(b"export A=1\n" + BLOCK_B)
    link = tmp_path / ".zshrc"
    link.symlink_to(target)
    path_shim.remove_shim_and_profile_block(tmp_path, now=NOW)
    assert link.is_symlink() and link.resolve() == target.resolve()
    assert target.read_bytes() == b"export A=1\n"


def test_remove_can_leave_profiles_alone(tmp_path):
    path_shim.write_shim(tmp_path / "clone", tmp_path)
    profile = tmp_path / ".zshrc"
    profile.write_bytes(BLOCK_B)
    assert path_shim.remove_shim_and_profile_block(tmp_path, profiles=False) == [
        str(path_shim.shim_path(tmp_path, command)) for command in path_shim.COMMANDS
    ]
    assert profile.read_bytes() == BLOCK_B
    assert list(tmp_path.glob("*.embeddington-bak-*")) == []


def test_failed_edit_names_the_backup(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_text("x\n")
    profile.chmod(0o444)  # readable (so it is backed up), not appendable
    if os.access(profile, os.W_OK):
        pytest.skip("running as a user that ignores file modes")
    out = console()
    env = {"SHELL": "/bin/zsh", "PATH": "/usr/bin", "HOME": str(tmp_path)}
    got = path_shim.offer_path_entry(
        out,
        home=tmp_path,
        env=env,
        platform="linux",
        assume_yes=False,
        input_fn=lambda: "y",
        now=NOW,
    )
    assert got == "failed"
    assert ".zshrc.embeddington-bak-20261204060000" in out.file.getvalue()


def test_shim_target_is_the_clones_console_script(tmp_path):
    target = path_shim.shim_target(tmp_path)
    assert target == tmp_path.resolve() / ".venv" / "bin" / "embeddington"
    path_shim.write_shim(tmp_path, tmp_path)
    assert f'exec "{target}" "$@"' in path_shim.shim_path(tmp_path).read_text()


# --- add_profile_block: the write itself, shared by the offer and the path-entry applier --


def test_offer_path_entry_unchanged_behaviour(tmp_path, monkeypatch):
    """The offer still backs up and appends, and it does so through add_profile_block."""
    calls = []
    real = path_shim.add_profile_block

    def spy(profile, *, now=None):
        calls.append((profile, now))
        return real(profile, now=now)

    monkeypatch.setattr(path_shim, "add_profile_block", spy)
    profile = tmp_path / ".zshrc"
    profile.write_bytes(b"export A=1\n")
    assert offer(tmp_path) == "added"
    assert calls == [(profile, NOW)]
    assert profile.read_bytes() == b"export A=1\n" + BLOCK_B
    assert (tmp_path / ".zshrc.embeddington-bak-20261204060000").read_bytes() == b"export A=1\n"


def test_add_profile_block_backs_up_appends_and_returns_the_backup(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_bytes(LATIN1)
    backup = path_shim.add_profile_block(profile, now=NOW)
    assert backup == tmp_path / ".zshrc.embeddington-bak-20261204060000"
    assert backup.read_bytes() == LATIN1
    assert profile.read_bytes() == LATIN1 + BLOCK_B


def test_add_profile_block_is_idempotent(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_bytes(b"x\n")
    path_shim.add_profile_block(profile, now=NOW)
    later = datetime(2026, 12, 4, 7, 0, 0)
    assert path_shim.add_profile_block(profile, now=later) is None
    assert profile.read_bytes() == b"x\n" + BLOCK_B
    assert [p.name for p in tmp_path.glob("*.embeddington-bak-*")] == [
        ".zshrc.embeddington-bak-20261204060000"
    ]


def test_add_profile_block_creates_a_missing_profile_without_a_backup(tmp_path):
    profile = tmp_path / ".bashrc"
    assert path_shim.add_profile_block(profile, now=NOW) is None
    assert profile.read_bytes() == BLOCK_B
    assert list(tmp_path.glob("*.embeddington-bak-*")) == []


def test_add_profile_block_failure_carries_the_backup(tmp_path):
    profile = tmp_path / ".zshrc"
    profile.write_text("x\n")
    profile.chmod(0o444)  # readable (so it is backed up), not appendable
    if os.access(profile, os.W_OK):
        pytest.skip("running as a user that ignores file modes")
    with pytest.raises(path_shim.ProfileEditError) as exc:
        path_shim.add_profile_block(profile, now=NOW)
    assert isinstance(exc.value, OSError)
    assert exc.value.backup == tmp_path / ".zshrc.embeddington-bak-20261204060000"


def test_has_profile_block(tmp_path):
    profile = tmp_path / ".zshrc"
    assert path_shim.has_profile_block(profile) is False  # missing
    profile.write_bytes(b"export A=1\n")
    assert path_shim.has_profile_block(profile) is False
    profile.write_bytes(b"export A=1\n" + BLOCK_B)
    assert path_shim.has_profile_block(profile) is True


def test_a_line_that_was_commented_out_isnt_there(tmp_path):
    """The marker alone puts nothing on the PATH, so the offer is made, and a yes adds it."""
    profile = tmp_path / ".zshrc"
    profile.write_text(f"{path_shim.PROFILE_MARKER}\n# {path_shim.PROFILE_EXPORT}\n")
    assert path_shim.has_profile_block(profile) is False
    assert offer(tmp_path, answers=("n",)) == "declined"
    assert offer(tmp_path) == "added"
    assert profile.read_text().endswith(BLOCK) and path_shim.has_profile_block(profile)


@pytest.mark.parametrize(
    "line, there",
    [
        ('export PATH="$PATH:$HOME/.local/bin"', True),
        ('  export PATH="$HOME/.local/bin:$PATH"  ', True),
        ('  # export PATH="$HOME/.local/bin:$PATH"', False),
        ("export EDITOR=vi", False),
        ("", False),
    ],
)
def test_our_line_may_have_been_edited(tmp_path, line, there):
    """A person who changed it has it, and isn't asked about it every night."""
    profile = tmp_path / ".zshrc"
    profile.write_text(f"{path_shim.PROFILE_MARKER}\n{line}\n")
    assert path_shim.has_profile_block(profile) is there
    path_shim.add_profile_block(profile)
    assert profile.read_text().count(path_shim.PROFILE_MARKER) == (1 if there else 2)


@pytest.mark.parametrize("name", ["plain", "cost$HOME", 'q"uote', "back\\slash"])
def test_a_shim_for_us_is_found_whatever_the_folders_name(tmp_path, monkeypatch, name):
    target = path_shim.shim_target(tmp_path / name)
    target.parent.mkdir(parents=True)
    target.write_text("")
    path_shim.write_shim(tmp_path / name, tmp_path)
    monkeypatch.setattr(path_shim, "_own_script", lambda: target)
    env = {"PATH": str(path_shim.shim_dir(tmp_path))}
    assert path_shim.person_command("pending", env=env) == "embeddington pending"
