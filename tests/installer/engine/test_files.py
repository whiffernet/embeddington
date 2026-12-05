"""Tests for the engine's private, atomic file writer."""

import os

import pytest

from installer.engine import files


def test_write_private_creates_a_0600_file_and_its_directory(tmp_path):
    target = tmp_path / "state" / "pending" / "x.json"
    files.write_private(target, "hello\n")
    assert target.read_text() == "hello\n"
    assert target.stat().st_mode & 0o777 == 0o600
    assert [p.name for p in target.parent.iterdir()] == ["x.json"]  # no temp file left


def test_write_private_tightens_an_existing_open_file(tmp_path):
    target = tmp_path / "errors.jsonl"
    target.write_text("old\n")
    target.chmod(0o644)
    files.write_private(target, "new\n")
    assert target.read_text() == "new\n"
    assert target.stat().st_mode & 0o777 == 0o600


def test_a_failed_write_leaves_the_original_and_no_temp_file(tmp_path, monkeypatch):
    target = tmp_path / "x.json"
    target.write_text("original\n")

    def broken_replace(_src, _dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken_replace)
    with pytest.raises(OSError):
        files.write_private(target, "new\n")
    assert target.read_text() == "original\n"
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]
