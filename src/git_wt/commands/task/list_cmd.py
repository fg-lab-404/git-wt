# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt task list``: show the current task's worktrees."""

import click

from git_wt import console, task, worktree
from git_wt.commands.task.task_worktrees import (
    disk_only_checkouts_message,
    git_only_task_members,
    task_members_on_disk,
)


# git-wt task list
#   Inside a task folder: prints each worktree's folder, branch, local changes as
#   `git-wt list` shows them, and the project it belongs to. A worktree whose
#   folder was deleted reads missing.
@click.command("list")
def cli() -> None:
    """List the task's worktrees, branches, and local changes."""
    current = task.find_task()
    console.echo(f"Task {console.tilde_path(current.path)}")
    members, disk_only_checkouts = task_members_on_disk(current)
    members = sorted(
        [*members, *git_only_task_members(current)],
        key=lambda member: member.folder_name,
    )
    if disk_only_checkouts:
        console.warn(disk_only_checkouts_message(disk_only_checkouts))
    if not members:
        if not disk_only_checkouts:
            console.echo("No worktrees. Add one with: git-wt task add <repo>")
        return
    change_rows = worktree.code_change_rows([member.wt for member in members])
    rows = [
        (member.folder_name, *change_row, console.tilde_path(member.project.root))
        for member, change_row in zip(members, change_rows, strict=True)
    ]
    for line in console.align_columns_for_display(rows):
        console.echo(line)
