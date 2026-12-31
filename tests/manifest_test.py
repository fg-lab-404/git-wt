# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for manifest resolution, copying, and diffing."""

from collections.abc import Sequence
from pathlib import Path

import pytest

from git_wt import manifest
from git_wt.config import ProjectConfig
from git_wt.manifest import ManifestChangeState, ManifestEntry
from git_wt.project import Project
from tests.conftest import commit_files, make_worktree, mode, write_files

SECRET_MODE = 0o600


def populate(project: Project) -> None:
    """Create a mix of untracked and tracked files under main/."""
    write_files(
        project.main,
        {
            "a.local": "a",
            "b.local": "b",
            "conf/x/y.secret": "y",
            "dir/n/deep.txt": "d",
            "flat/f1": "1",
            "flat/sub/f2": "2",
        },
    )
    commit_files(project.main, {"b.local": "b"})


def config(*, copy: Sequence[str], exclude: Sequence[str] = ()) -> ProjectConfig:
    """Build a config with the given manifest lists."""
    return ProjectConfig(copy=tuple(copy), exclude=tuple(exclude))


def rels(entries: Sequence[ManifestEntry]) -> list[str]:
    """Return the relative paths of ``entries``."""
    return [entry.rel for entry in entries]


@pytest.mark.parametrize(
    ("copy", "exclude", "expected"),
    [
        pytest.param(
            ["*.local", "conf/**/*.secret", "dir/", "flat/*"],
            [],
            ["a.local", "conf/x/y.secret", "dir/n/deep.txt", "flat/f1"],
            id="globs-skip-tracked",
        ),
        pytest.param(["flat"], [], ["flat/f1", "flat/sub/f2"], id="literal-dir"),
        pytest.param(["flat/**"], [], ["flat/f1", "flat/sub/f2"], id="double-star"),
        pytest.param(
            ["*.local", "flat/"],
            ["*.local", "flat/sub/*"],
            ["flat/f1"],
            id="exclude",
        ),
        pytest.param(["flat/"], ["flat/*"], ["flat/sub/f2"], id="exclude-one-level"),
        pytest.param([".env", "nope/"], [], [], id="missing"),
        pytest.param([".git/HEAD", ".git/"], [], [], id="git-dir"),
    ],
)
def test_resolve_patterns(
    project: Project,
    copy: list[str],
    exclude: list[str],
    expected: list[str],
) -> None:
    """Globs, dirs, and excludes pick files; tracked, missing, and .git/ files drop."""
    populate(project)
    entries = manifest.resolve(project, config(copy=copy, exclude=exclude))
    assert rels(entries) == expected


def test_copy_preserves_mode_and_creates_parents(project: Project) -> None:
    """Copies keep their mode bits and nested destination directories are created."""
    write_files(project.main, {"conf/x/y.secret": "y"})
    (project.main / "conf" / "x" / "y.secret").chmod(SECRET_MODE)
    entries = manifest.resolve(project, config(copy=["conf/**/*.secret"]))
    dest = make_worktree(project, "u/test/dest")
    manifest.copy(entries, dest)
    target = dest / "conf" / "x" / "y.secret"
    assert target.read_text() == "y"
    assert mode(target) == SECRET_MODE


def test_diff_classifies(project: Project) -> None:
    """Each entry is new, identical, or different in the destination."""
    write_files(project.main, {"a.local": "a", "b.local": "b", "c.local": "c"})
    entries = manifest.resolve(project, config(copy=["*.local"]))
    dest = make_worktree(project, "u/test/dest")
    write_files(dest, {"a.local": "a", "b.local": "changed"})
    states = {change.entry.rel: change.state for change in manifest.diff(entries, dest)}
    assert states == {
        "b.local": ManifestChangeState.DIFFERS,
        "c.local": ManifestChangeState.NEW,
    }


def test_copy_replaces_read_only_files(project: Project) -> None:
    """A read-only copy from an earlier sync is replaced, not a permission error."""
    write_files(project.main, {"cert.pem": "new"})
    dest = make_worktree(project, "u/test/dest")
    write_files(dest, {"cert.pem": "old"})
    (dest / "cert.pem").chmod(0o400)
    entry = ManifestEntry("cert.pem", project.main / "cert.pem")
    manifest.copy([entry], dest)
    assert (dest / "cert.pem").read_text() == "new"


def test_copy_skips_files_the_destination_tracks(project: Project) -> None:
    """A file the destination checkout tracks keeps that checkout's content."""
    populate(project)
    entries = manifest.resolve(project, config(copy=["a.local"]))
    dest = make_worktree(project, "u/test/dest")
    commit_files(dest, {"a.local": "tracked here"})
    assert manifest.copy(entries, dest) == []
    assert (dest / "a.local").read_text() == "tracked here"


def test_copy_skips_targets_behind_a_symlink_out_of_the_worktree(
    project: Project,
    tmp_path: Path,
) -> None:
    """A file reached through a directory symlink both checkouts share survives."""
    shared = tmp_path / "shared"
    write_files(shared, {"x.local": "keep"})
    (project.main / "shared").symlink_to(shared)
    dest = make_worktree(project, "u/test/dest")
    (dest / "shared").symlink_to(shared)
    entries = manifest.resolve(project, config(copy=["shared/"]))
    assert manifest.copy(entries, dest) == []
    assert (shared / "x.local").read_text() == "keep"
