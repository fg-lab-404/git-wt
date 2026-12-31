# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt task remove``: remove the current task's worktrees, then its folder."""

from pathlib import Path

import click

from git_wt import console, shell, worktree
from git_wt.commands.task.task_worktrees import (
    TaskMember,
    disk_only_checkouts_message,
    git_only_task_members,
    task_members_on_disk,
)
from git_wt.errors import GitWtError, raise_failures
from git_wt.locking import locked_project, locked_task
from git_wt.task import Task
from git_wt.worktree import RemovalOptions


# git-wt task remove [--force] [--no-hooks]
#   Inside a task folder: removes each worktree and its branch as
#   `git-wt remove` does, then the task folder. A worktree that fails to go
#   keeps the task folder. The shell moves out of a removed folder.
#   --force removes even with local changes or unpushed commits.
@click.command("remove")
@click.option(
    "--force",
    is_flag=True,
    help="Remove even with local changes or unpushed commits.",
)
@click.option("--no-hooks", is_flag=True, help="Skip the pre_remove hooks.")
def cli(*, force: bool, no_hooks: bool) -> None:
    """Remove the task's worktrees and branches, then its folder."""
    with locked_task() as current:
        _remove_all(current, force=force, no_hooks=no_hooks)


def _remove_all(current: Task, *, force: bool, no_hooks: bool) -> None:
    """Remove the worktrees of ``current``, then its folder; the lock is held."""
    task_members, disk_only_checkouts = task_members_on_disk(current)
    # A disk-only checkout may be a git-only worktree moved within the
    # folder -> keep the git-only ones until `git worktree repair` links it again.
    git_only_may_be_renamed = bool(disk_only_checkouts)
    git_only = [] if git_only_may_be_renamed else git_only_task_members(current)
    members = sorted([*task_members, *git_only], key=lambda member: member.folder_name)
    removal = RemovalOptions.from_cli_flags(force=force, no_hooks=no_hooks)
    failed: list[str] = []
    moved_to: Path | None = None
    parent = current.path.parent
    start = _working_directory()
    try:
        for member in members:
            try:
                moved_to = _remove_member(member, removal) or moved_to
            except (GitWtError, OSError) as exc:
                console.fail(f"{member.folder_name}: {exc}")
                failed.append(member.folder_name)
        raise_failures(failed, len(members), "removal")
        remaining, disk_only_checkouts = task_members_on_disk(current)
        if disk_only_checkouts:
            problem = disk_only_checkouts_message(disk_only_checkouts)
            msg = f"{problem}, then `git-wt task remove` again"
            raise GitWtError(msg)
        if remaining:
            names = ", ".join(member.folder_name for member in remaining)
            msg = f"{names} is still in the task folder; run `git-wt task remove` again"
            raise GitWtError(msg)
        worktree.leave(current.path, parent)
        left = current.remove()
        if left:
            console.note(
                f"kept {console.tilde_path(current.path)}, "
                f"which still holds: {', '.join(left)}",
            )
            return
        moved_to = parent
        console.ok(f"Removed {console.tilde_path(current.path)}")
    finally:
        _follow(moved_to, start, parent)


def _follow(moved_to: Path | None, start: Path | None, parent: Path) -> None:
    """Move the shell to where the removal left git-wt.

    The destination is ``moved_to``. When that is ``None``, it is the working
    directory, if that differs from ``start`` and ``start`` no longer exists.
    ``parent`` is reported as the task folder, any other destination as a worktree.
    """
    now = _working_directory()
    # A step after git-wt left a removed folder failed -> still move the shell.
    start_gone = start is None or not start.exists()
    if moved_to is None and now is not None and now != start and start_gone:
        moved_to = now
    shell.follow(moved_to, "task folder" if moved_to == parent else "worktree")


def _working_directory() -> Path | None:
    """Return this process's working directory, or ``None`` when it is gone."""
    try:
        return Path.cwd()
    except OSError:
        return None


def _remove_member(member: TaskMember, removal: RemovalOptions) -> Path | None:
    """Remove ``member`` under its project's lock; return where git-wt went."""
    with locked_project(member.project.root) as (project, config):
        wt = worktree.worktree_at_path(project, member.wt.path)
        if wt is None:
            return None
        removed = worktree.remove(project, config, wt, removal)
        removed.report_removed()
        return removed.moved_to
