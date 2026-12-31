# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for git-wt's private temp directory."""

from pathlib import Path

import pytest

from git_wt.tempdir import DIR_MODE, FILE_MODE, TempDir
from tests.conftest import mode

LOOSE_MODE = 0o755


def test_open_creates_a_private_directory_and_file(tmp_path: Path) -> None:
    """The directory and its files are created owner-only; opening appends."""
    temp = TempDir(tmp_path / "t")
    with temp.open("log") as handle:
        handle.write("one\n")
    with temp.open("log") as handle:
        handle.write("two\n")
    assert mode(temp.path) == DIR_MODE
    assert mode(temp.path / "log") == FILE_MODE
    assert (temp.path / "log").read_text() == "one\ntwo\n"


def test_a_loose_directory_of_yours_is_tightened(tmp_path: Path) -> None:
    """A directory you own that others can enter is made owner-only."""
    temp = TempDir(tmp_path / "t")
    temp.path.mkdir()
    temp.path.chmod(LOOSE_MODE)
    temp.ensure()
    assert mode(temp.path) == DIR_MODE


@pytest.mark.parametrize("kind", ["symlink", "file"])
def test_only_a_real_directory_is_used(tmp_path: Path, kind: str) -> None:
    """A symlink or a file where the directory belongs is refused."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    temp = TempDir(tmp_path / "t")
    if kind == "symlink":
        temp.path.symlink_to(elsewhere)
    else:
        temp.path.write_text("")
    with pytest.raises(PermissionError, match="not a directory owned by you"):
        temp.open("log")
    assert list(elsewhere.iterdir()) == []


def test_files_are_never_opened_through_a_symlink(tmp_path: Path) -> None:
    """A symlink planted inside the directory is refused, not followed."""
    temp = TempDir(tmp_path / "t")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n")
    (temp.ensure() / "log").symlink_to(victim)
    with pytest.raises(OSError, match="symbolic links"):
        temp.open("log")
    assert victim.read_text() == "keep\n"


def test_overwrite_replaces_the_whole_file(tmp_path: Path) -> None:
    """Overwriting leaves only the new contents."""
    temp = TempDir(tmp_path / "t")
    target = temp.ensure() / "cd-abc"
    target.write_text("a much longer earlier value")
    temp.overwrite(target, b"short")
    assert target.read_bytes() == b"short"


def test_overwrite_only_changes_existing_files_inside(tmp_path: Path) -> None:
    """Files outside the directory are refused, and missing ones are not created."""
    temp = TempDir(tmp_path / "t")
    outside = tmp_path / "notes.txt"
    outside.write_text("keep\n")
    with pytest.raises(PermissionError, match="is not in"):
        temp.overwrite(outside, b"x")
    assert outside.read_text() == "keep\n"
    missing = temp.ensure() / "cd-gone"
    with pytest.raises(FileNotFoundError):
        temp.overwrite(missing, b"x")
    assert not missing.exists()
