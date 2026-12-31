# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt pull``: bring a PR/MR worktree to its latest version."""

import click

from git_wt import completion, console, worktree
from git_wt.locking import locked_project


# git-wt pull [<name>] [--force]
#   Brings the worktree of a pull/merge request (<name> as switch takes it, or
#   the worktree that holds the working directory) to its latest head, whether
#   the author added commits or rewrote them. Local changes, and commits no
#   remote, checkout, or pull/merge request holds, stop it unless --force.
@click.command("pull")
@click.argument(
    "name",
    required=False,
    shell_complete=completion.complete_worktree_ids,
)
@click.option("--force", is_flag=True, help="Discard local changes and commits.")
def cli(name: str | None, *, force: bool) -> None:
    """Update a PR/MR worktree to its latest version.

    Without NAME, update the worktree that holds the working directory. Its branch
    is reset to the pull or merge request's head, so rewritten commits come
    through too.
    """
    with locked_project() as (project, config):
        if name is None:
            wt = worktree.at_cwd(project)
            if wt is None:
                msg = "not inside a worktree; pass <name>"
                raise click.UsageError(msg)
        else:
            wt = worktree.worktree_by_id(project, config, name)
        pulled = worktree.pull(project, config, wt, force=force)
    worktree_id = pulled.worktree_id
    after = console.short_sha(pulled.after)
    if pulled.before == pulled.after:
        console.ok(f"{worktree_id} is up to date at {after}")
    else:
        before = console.short_sha(pulled.before or "")
        console.ok(f"Updated {worktree_id} to {after} (was {before})")
