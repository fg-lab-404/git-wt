# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Find the worktrees a task folder holds, for ``task list`` and ``task remove``."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING

from git_wt import worktree
from git_wt.errors import GitWtError, NotAProjectError
from git_wt.external_clis import git
from git_wt.log import logger
from git_wt.project import MAIN_DIR, Project, comparable_path, find_project

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from git_wt.task import Task
    from git_wt.worktree import Worktree


@dataclass(frozen=True)
class TaskMember:
    """A worktree in a task folder and the project it belongs to."""

    project: Project
    wt: Worktree

    @property
    def folder_name(self) -> str:
        """Return the worktree's folder name: ~/tasks/fix-login/api -> api."""
        return self.wt.path.name

    @classmethod
    def from_folder_path(cls, child: Path) -> TaskMember | str | None:
        """Return ``child`` as a task's worktree, a disk-only checkout's name, or None.

        A task's worktree is a subfolder, not a symlink, holding a ``.git`` file and
        registered at that place as a worktree of a git-wt managed project. git lists a
        linked worktree at the place it was created, so a moved or copied task
        folder's checkouts come back as names, and so do checkouts git can't open,
        as after their project moved, and checkouts of a project git-wt can't
        confirm. A worktree of a repo outside git-wt, and a subfolder git-wt can't
        read, are ``None``.
        """
        try:
            if child.is_symlink() or not (child / ".git").is_file():
                return None
        except OSError as exc:
            logger.info("%s is not a task worktree: %s", child, exc)
            return None
        try:
            project = find_project(child, allow_moved=True)
        except NotAProjectError:
            common = git.common_dir(child)
            # git still opens it, and its main checkout isn't a main/ folder ->
            # a worktree of a repo outside git-wt, plain content of the folder.
            outside = common is not None and common.parent.name != MAIN_DIR
            return None if outside else child.name
        except (GitWtError, OSError) as exc:
            logger.info("%s is not a task worktree: %s", child, exc)
            return child.name
        try:
            wt = worktree.worktree_at_path(project, child)
        except (GitWtError, OSError) as exc:
            logger.info("%s is not a task worktree: %s", child, exc)
            return child.name
        return child.name if wt is None else cls(project, wt)


def task_members_on_disk(of: Task) -> tuple[list[TaskMember], list[str]]:
    """Return the task's worktrees and its disk-only checkouts, in folder-name order."""
    with ThreadPoolExecutor() as pool:
        found = list(pool.map(TaskMember.from_folder_path, sorted(of.path.iterdir())))
    members = [each for each in found if isinstance(each, TaskMember)]
    return members, [each for each in found if isinstance(each, str)]


def git_only_task_members(of: Task) -> list[TaskMember]:
    """Return the worktrees the task's projects list in its folder that are gone.

    A listed project git-wt can't open is skipped.
    """
    found: list[TaskMember] = []
    for root in of.projects:
        try:
            project = find_project(root, allow_moved=True)
            listed = worktree.list_worktrees(project)
        except (GitWtError, OSError) as exc:
            logger.info("%s: not checked for git-only task members: %s", root, exc)
            continue
        found += [
            TaskMember(project, wt)
            for wt in listed
            if comparable_path(wt.path.parent) == comparable_path(of.path)
            and not wt.path.exists(follow_symlinks=False)
        ]
    return found


def disk_only_checkouts_message(names: Sequence[str]) -> str:
    """Return the problem and the fixes for checkouts no project lists here."""
    return (
        f"no git-wt managed project lists {', '.join(names)} as a worktree here; "
        "if this task folder moved, run `git-wt repair` here (or in the "
        "project if the project moved); if it is a copy, delete those folders"
    )
