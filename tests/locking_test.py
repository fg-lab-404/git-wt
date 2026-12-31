# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for the per-project lock."""

import subprocess
import sys
from pathlib import Path
from typing import TextIO

import pytest

from git_wt.errors import GitWtError, LockTimeoutError
from git_wt.locking import lock_path, project_lock, task_lock
from git_wt.project import Project
from git_wt.tempdir import TEMP_DIR
from tests.conftest import make_config, write_config


def test_lock_path_follows_symlinks(project: Project, tmp_path: Path) -> None:
    """A symlinked root maps to the same lock file."""
    alias = tmp_path / "alias"
    alias.symlink_to(project.root)
    assert lock_path(Project(alias)) == lock_path(project)


def test_nested_acquire_times_out(project: Project) -> None:
    """A second holder waits, then gives up with the lock exit code."""
    with (
        project_lock(project),
        pytest.raises(LockTimeoutError, match="gave up"),
        project_lock(project, timeout=0.15),
    ):
        pass


def test_task_lock_times_out_naming_the_folder(project: Project) -> None:
    """A task folder's lock is its own: the project lock at that path is free."""
    with (
        task_lock(project.root),
        project_lock(project, timeout=0),
        pytest.raises(LockTimeoutError, match="task folder"),
        task_lock(project.root, timeout=0.15),
    ):
        pass


def test_task_lock_takes_a_path_that_is_not_utf8(tmp_path: Path) -> None:
    """A folder name with bytes that aren't UTF-8 still gets a lock."""
    with task_lock(tmp_path / "task-\udce9"):
        pass


def test_lock_file_is_deleted_on_release(project: Project) -> None:
    """The lock file exists only while the lock is held."""
    with project_lock(project):
        assert lock_path(project).is_file()
    assert not lock_path(project).exists()


def test_lock_on_a_deleted_file_is_retried(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A waiter that locks a file the last holder deleted waits for the new holder."""
    path = lock_path(project)
    stale = TEMP_DIR.open(path.name)
    path.unlink()
    real_open = TEMP_DIR.open
    handles = iter([stale])

    def open_stale_first(name: str) -> TextIO:
        return next(handles, None) or real_open(name)

    with project_lock(project):
        monkeypatch.setattr(TEMP_DIR, "open", open_stale_first)
        with (
            pytest.raises(LockTimeoutError, match="gave up"),
            project_lock(project, timeout=0.15),
        ):
            pass
    assert stale.closed


def test_concurrent_adds_serialize(project: Project) -> None:
    """Two simultaneous ``add`` runs both succeed, one after the other."""
    marks = project.root / "marks"
    hook = f'echo start >> "{marks}"; sleep 0.1; echo end >> "{marks}"'
    write_config(project, make_config(post_create=[hook]))
    children = [
        subprocess.Popen(  # noqa: S603
            [sys.executable, "-m", "git_wt", "add", name],
            cwd=project.main,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        for name in ("one", "two")
    ]
    outputs = [child.communicate()[0] for child in children]
    assert [child.returncode for child in children] == [0, 0], outputs
    assert project.worktree_path("u/test/one").is_dir()
    assert project.worktree_path("u/test/two").is_dir()
    assert marks.read_text().split() == ["start", "end", "start", "end"]


@pytest.mark.usefixtures("temp_dir")
def test_lock_symlink_is_not_followed(tmp_path: Path) -> None:
    """A symlink planted at the lock path is refused, not followed."""
    project = Project(tmp_path / "proj")
    victim = tmp_path / "victim.txt"
    victim.write_text("keep\n")
    TEMP_DIR.ensure()
    lock_path(project).symlink_to(victim)
    with (
        pytest.raises(GitWtError, match="cannot open lock file"),
        project_lock(project),
    ):
        pass
    assert victim.read_text() == "keep\n"
