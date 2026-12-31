# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt repair``: repair worktree links, tasks, and PR/MR URLs after a move."""

from pathlib import Path

import click

from git_wt import console, repair, task
from git_wt.errors import ConfigError, GitWtError
from git_wt.project import find_enclosing_project, find_project


def _repair_task() -> bool:
    """Repair the task folder around cwd; return False when not inside a task."""
    try:
        current = task.find_task()
    except ConfigError:
        raise
    except GitWtError:
        return False
    result = repair.repair_task_folder(current)
    for name in result.repaired:
        console.ok(f"Repaired {name}")
    for warning in result.warnings:
        console.warn(warning)
    if not result.changed and not result.warnings:
        console.ok("Already up to date")
    return True


# git-wt repair
#   Inside a project: repairs broken worktree links, renames matching task
#   folder worktrees when free, updates affected task configs, records the
#   current project root, and updates moved pull/merge request URLs.
#   Inside a task folder: repairs worktree links after the task folder moved.
#   Inside a moved standalone worktree: re-links that worktree and repairs its
#   project.
@click.command("repair")
def cli() -> None:
    """Repair worktree links, tasks, and PR/MR URLs after a move.

    Inside a project, re-links moved worktrees, renames matching task folder
    checkouts when free, updates task configs, records the project root, and
    updates moved pull/merge request URLs. Inside a task folder, re-links its
    worktrees after the task folder moved. Inside a moved standalone worktree,
    re-links that worktree and repairs its project.
    """
    project = find_enclosing_project()
    standalone_checkout: Path | None = None
    if project is None:
        if _repair_task():
            return
        project = find_project(allow_moved=True)
        standalone_checkout = Path.cwd()
    result = repair.repair_project(project, standalone_checkout=standalone_checkout)
    if result.root_updated:
        console.ok(f"Recorded project root {console.tilde_path(project.root)}")
    result.report()
    if not result.changed and not result.warnings:
        console.ok("Already up to date")
