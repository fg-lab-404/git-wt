# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt task add``: add a worktree of each repo to the current task."""

from pathlib import Path

import click

from git_wt.commands.options import (
    CLICK_OPTION_BRANCH_FROM_REMOTE,
    CLICK_OPTION_SKIP_POST_CREATE_HOOKS,
)
from git_wt.commands.task.task_creation import (
    create_members,
    task_creation_pre_validate,
)
from git_wt.errors import raise_failures
from git_wt.locking import locked_task
from git_wt.worktree import BranchSourceType


# git-wt task add <repo>... [--remote] [--no-hooks]
#   Inside a task folder: adds a worktree of each <repo>, as `task new` does.
#   The shell stays where it is.
@click.command("add")
@click.argument(
    "repos",
    metavar="REPO...",
    nargs=-1,
    required=True,
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
@CLICK_OPTION_BRANCH_FROM_REMOTE
@CLICK_OPTION_SKIP_POST_CREATE_HOOKS
def cli(
    repos: tuple[Path, ...],
    *,
    source_type: BranchSourceType,
    no_hooks: bool,
) -> None:
    """Add each REPO as a worktree inside the current task folder."""
    with locked_task() as current:
        projects = task_creation_pre_validate(repos, current, source_type)
        failed = create_members(current, projects, source_type, run_hooks=not no_hooks)
    raise_failures(failed, len(projects), "repo")
