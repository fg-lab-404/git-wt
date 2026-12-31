# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt task new``: create a task folder with a worktree of each repo."""

from pathlib import Path

import click

from git_wt import console, shell, task
from git_wt.commands.options import (
    CLICK_OPTION_BRANCH_FROM_REMOTE,
    CLICK_OPTION_SKIP_POST_CREATE_HOOKS,
)
from git_wt.commands.task.task_creation import (
    create_members,
    task_creation_pre_validate,
)
from git_wt.errors import GitWtError, raise_failures
from git_wt.locking import task_lock
from git_wt.task import Task
from git_wt.worktree import BranchSourceType


# git-wt task new <dir> <repo>... [--remote] [--no-hooks]
#   Creates task folder <dir> and, for each <repo>, a worktree at
#   <dir>/<project folder name> plus its post_create hooks. <dir> ends in the
#   task's name, normalized like `add`'s <name> (`Fix Login` -> fix-login);
#   each repo turns it into a branch through its [naming] template. <repo> is
#   the path to a git-wt managed project. The shell moves into <dir>.
#   --remote takes the branch from a remote; see the help text.
#   Example: `git-wt task new ~/tasks/fix-login ~/code/api ~/code/web` creates
#   ~/tasks/fix-login/api and ~/tasks/fix-login/web on branch u/alice/fix-login.
@click.command("new")
@click.argument(
    "folder",
    metavar="DIR",
    type=click.Path(file_okay=False, path_type=Path),
)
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
    folder: Path,
    repos: tuple[Path, ...],
    *,
    source_type: BranchSourceType,
    no_hooks: bool,
) -> None:
    """Create task folder DIR with a worktree of each REPO.

    With the default naming template and git user dana, `task new ~/tasks/login`
    puts each REPO's worktree on:

    \b
    REPO                            -> u/dana/login, local or new from origin/HEAD
    --remote REPO                   -> u/dana/login if a remote has it, else login
    REPO, u/dana/login on a remote  -> error (pass --remote)
    """  # noqa: D301
    path = task.normalize_task_folder_path(folder)
    with task_lock(path):
        if task.task_at(path) is not None:
            add = f"cd {console.shell_path(path)} && git-wt task add <repo>"
            msg = f"{path} is already a task folder; add repos with: {add}"
            raise GitWtError(msg)
        projects = task_creation_pre_validate(repos, Task(path), source_type)
        with task.open_task(path) as opened_task:
            failed = create_members(
                opened_task,
                projects,
                source_type,
                run_hooks=not no_hooks,
            )
    if len(failed) < len(projects):
        shell.cd_or_hint(path)
    raise_failures(failed, len(projects), "repo")
