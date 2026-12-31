# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt add``: create a worktree and its branch."""

from dataclasses import replace
from pathlib import Path

import click

from git_wt import change_requests, console, shell, task, worktree
from git_wt.commands.options import (
    CLICK_OPTION_BRANCH_FROM_REMOTE,
    CLICK_OPTION_SKIP_POST_CREATE_HOOKS,
)
from git_wt.errors import GitWtError
from git_wt.locking import locked_project, task_lock
from git_wt.worktree import BranchSourceType, CreatedWorktree, CreationOptions


# git-wt add <name> [--remote] [--no-hooks] [--task <dir>]
#   Creates a worktree for <name>, then runs the post_create hooks.
#   Worktree path: <project>/worktrees/<branch>
#   Branch: a <name> without a slash is normalized and expanded through the
#   [naming] template (default u/<git-user-first-name>/<name>). A name containing "/"
#   is used as the branch verbatim. The branch is an existing local one, or a
#   new one from origin/HEAD; a name a remote has, or a pull/merge request
#   reference, is refused and needs --remote.
#   Example: `git-wt add fix-login` creates branch u/your-name/fix-login at
#   <project>/worktrees/u/your-name/fix-login.
#   --remote takes <name> from a remote; see the help text.
#   --no-hooks skips the hooks.
#   --task <dir> puts the worktree at <dir>/<project folder name> instead and
#   moves the shell to <dir>, which becomes a task folder if it isn't one, named
#   as `task new` names it. A pull/merge request can't go in a task folder.
@click.command("add")
@click.argument("name")
@CLICK_OPTION_BRANCH_FROM_REMOTE
@CLICK_OPTION_SKIP_POST_CREATE_HOOKS
@click.option(
    "--task",
    "task_folder",
    metavar="DIR",
    type=click.Path(file_okay=False, path_type=Path),
    help="Put the worktree in task folder DIR, made a task if needed.",
)
def cli(
    name: str,
    *,
    source_type: BranchSourceType,
    no_hooks: bool,
    task_folder: Path | None,
) -> None:
    """Create a worktree for NAME, or from a remote with --remote.

    With the default naming template and git user dana:

    \b
    login                 -> branch u/dana/login, existing or new from origin/HEAD
    feat/login            -> branch feat/login
    --remote login        -> u/dana/login if a remote has it, else login
    --remote feat/login   -> feat/login, from the one remote that has it
    --remote 7            -> pr/alice/pr-7-feature (GitHub PR #7) or
                             mr/alice/mr-7-feature (GitLab MR !7)
    login, already pushed -> error (pass --remote)
    7                     -> error (pass --remote)

    A pull or merge request is named by its number, pr-<N>/mr-<N>, its URL, or
    a fork head label (owner:branch or group/project:branch). For a checkout
    from a fork, add asks before running your post_create hooks on its code.
    """  # noqa: D301
    options = CreationOptions(source_type, run_hooks=not no_hooks)
    if task_folder is None:
        with locked_project() as (project, config):
            created = worktree.create(project, config, name, options)
        destination = created.path
    else:
        created = _add_to_task(name, task_folder, options)
        destination = created.path.parent
    created.report_created()
    if created.skipped_post_create_hooks:
        _ask_to_run_skipped_hooks(created)
    shell.cd_or_hint(destination)


def _add_to_task(name: str, folder: Path, options: CreationOptions) -> CreatedWorktree:
    """Create the worktree for ``name`` in task ``folder``, made a task if needed.

    The task folder's lock is taken before the project's.
    """
    if change_requests.parse(name) is not None:
        msg = f"{name!r} is a pull/merge request, which can't go in a task folder"
        raise GitWtError(msg)
    path = task.normalize_task_folder_path(folder)
    with (
        task_lock(path),
        locked_project() as (project, config),
        task.open_task(path) as joined,
    ):
        # replace returns a copy of options with in_task changed, reusing its other
        # fields.
        return worktree.create(
            project,
            config,
            name,
            replace(options, in_task=joined),
        )


def _ask_to_run_skipped_hooks(created: CreatedWorktree) -> None:
    """Run the post_create hooks skipped for a fork's code if the user agrees.

    The question waits without the project lock. Without a terminal to ask on, the
    hooks are skipped.
    """
    question = f"Run your post_create hooks on code from {created.fork_name}?"
    if not (console.stdin_is_terminal() and console.ask(question)):
        created.note_skipped_hooks()
        return
    with locked_project() as (project, config):
        worktree.run_skipped_hooks(project, config, created)
