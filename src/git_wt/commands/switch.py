# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt switch``: move the shell into a worktree."""

import shlex

import click

from git_wt import completion, console, shell, task, worktree
from git_wt.config import load_project_config
from git_wt.errors import GitWtError
from git_wt.project import find_project


# git-wt switch <name>
#   NAME resolves as for add and remove; a pull/merge request reference finds
#   the worktree add made for it, without calling the remote provider. A task
#   folder worktree leads to its task folder. Without the shell integration,
#   prints the cd to run.
@click.command("switch")
@click.argument("name", shell_complete=completion.complete_worktree_ids)
def cli(name: str) -> None:
    """Move the shell into the worktree for NAME.

    NAME may be a pull/merge request reference, as add takes it, or the head
    branch of one from the repository itself. For a task folder worktree, the
    shell moves into its task folder.
    """
    project = find_project()
    wt = worktree.worktree_by_id(project, load_project_config(project), name)
    if not wt.path.is_dir():
        hint = f"git-wt remove {shlex.quote(name)}"
        msg = f"{wt.path} no longer exists; remove it with: {hint}"
        raise GitWtError(msg)
    member_of = task.worktree_task(project, wt.path)
    target = wt.path if member_of is None else member_of.path
    if not shell.request_cd(target):
        console.echo(f"cd {console.shell_path(target)}")
