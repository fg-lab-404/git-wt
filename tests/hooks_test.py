# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for the environment project hooks get and how their commands run."""

import os
import time
from pathlib import Path

import pytest

from git_wt import hooks
from git_wt.errors import HookError
from git_wt.hooks import HookContext
from git_wt.project import Project
from tests.conftest import make_task

BACKGROUND_SECONDS = 20


def test_worktree_name_is_the_path_under_worktrees(project: Project) -> None:
    """GIT_WT_WORKTREE_NAME is the worktree; GIT_WT_BRANCH is empty when detached."""
    env = HookContext(project, project.worktree_path("u/test/feat"), None).env("x")
    assert env["GIT_WT_WORKTREE_NAME"] == "u/test/feat"
    assert env["GIT_WT_BRANCH"] == ""


def test_worktree_name_outside_the_layout(project: Project, tmp_path: Path) -> None:
    """A worktree an agent placed elsewhere is named by its directory."""
    env = HookContext(project, tmp_path / "agent" / "wt", "b").env("x")
    assert env["GIT_WT_WORKTREE_NAME"] == "wt"


def test_worktree_name_in_a_task_folder(project: Project, tmp_path: Path) -> None:
    """A task folder's worktree is named <topic>/<directory>."""
    folder = make_task(tmp_path / "fix-login")
    env = HookContext(project, folder / "proj", "u/test/fix-login").env("x")
    assert env["GIT_WT_WORKTREE_NAME"] == "fix-login/proj"


def test_hooks_run_without_an_active_virtualenv(
    project: Project,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The virtualenv active where git-wt runs is not passed on to hooks."""
    venv = tmp_path / "venv"
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("PATH", f"{venv / 'bin'}{os.pathsep}/usr/bin")
    env = HookContext(project, project.main, None).env("post_create")
    assert "VIRTUAL_ENV" not in env
    assert env["PATH"] == "/usr/bin"


def test_missing_bash_is_a_hook_failure(
    project: Project,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without bash, hooks fail as hooks do, so tolerant hook lists only warn."""
    monkeypatch.setenv("PATH", str(tmp_path))
    ctx = HookContext(project, project.main, None)
    with pytest.raises(HookError, match="could not start"):
        hooks.run("pre_remove", ["true"], ctx)
    hooks.run_tolerant("pre_remove", ["true"], ctx, note="removal continues")


def test_background_jobs_do_not_hold_up_hooks(project: Project) -> None:
    """A hook that starts a background process finishes when the hook itself does."""
    started = time.monotonic()
    command = f"sleep {BACKGROUND_SECONDS} &"
    hooks.run("post_create", [command], HookContext(project, project.main, None))
    assert time.monotonic() - started < BACKGROUND_SECONDS / 2
