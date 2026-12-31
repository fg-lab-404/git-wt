# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt update-locals``: sync manifest files from main/ into every worktree."""

import click

from git_wt import console, hooks, manifest, worktree
from git_wt.config import ProjectConfig, load_project_config
from git_wt.errors import GitWtError
from git_wt.hooks import HookContext
from git_wt.locking import locked_project
from git_wt.log import logger
from git_wt.manifest import ManifestChange, ManifestChangeState
from git_wt.project import Project, find_project
from git_wt.worktree import Worktree

Plan = list[tuple[Worktree, list[ManifestChange]]]
REPLACE_NOTE = "(worktree's copy differs from main/, will be replaced)"


def _plan(project: Project, config: ProjectConfig) -> Plan:
    entries = manifest.resolve(project, config)
    return [
        (wt, manifest.diff(entries, wt.path))
        for wt in worktree.list_worktrees(project)
        if wt.path.is_dir()
    ]


def _print_plan(plan: Plan) -> int:
    """Print the plan and return how many files it changes."""
    if not plan:
        console.echo(worktree.NO_WORKTREES)
        return 0
    console.echo(f"Syncing from main/ to {len(plan)} worktree(s):")
    for wt, changes in plan:
        console.echo()
        console.echo(f"{wt.label}:")
        if not changes:
            console.echo("  (no changes)")
            continue
        width = max(len(change.entry.rel) for change in changes)
        for change in changes:
            rel = change.entry.rel.ljust(width)
            if change.state is ManifestChangeState.NEW:
                console.echo(f"  {console.ARROW} {rel}  (new)")
            else:
                console.echo(f"  {console.WARNING} {rel}  {REPLACE_NOTE}")
    total = sum(len(changes) for _, changes in plan)
    console.echo()
    console.echo(f"{len(plan)} worktree(s), {total} change(s).")
    return total


def _apply(project: Project, config: ProjectConfig, plan: Plan) -> None:
    synced = 0
    for wt, changes in plan:
        if not changes:
            continue
        manifest.write([change.entry for change in changes], wt.path)
        logger.info("synced %d manifest file(s) into %s", len(changes), wt.path)
        synced += 1
        hooks.run_tolerant(
            "post_update_locals",
            config.post_update_locals,
            HookContext(project, wt.path, wt.branch),
            note="the files were written",
        )
    console.ok(f"Synced {synced} worktree(s)")


# git-wt update-locals [--dry-run]
#   Copies the [manifest] files from main/ into every worktree.
#   Prompts before replacing a file whose content differs.
#   --dry-run prints the plan and exits.
@click.command("update-locals")
@click.option("--dry-run", is_flag=True, help="Print the plan and exit.")
def cli(*, dry_run: bool) -> None:
    """Copy [manifest] files from main/ into every worktree."""
    if dry_run:
        project = find_project()
        _print_plan(_plan(project, load_project_config(project)))
        return
    with locked_project() as (project, config):
        plan = _plan(project, config)
        if _print_plan(plan) == 0:
            return
        if not any(
            change.state is ManifestChangeState.DIFFERS
            for _, changes in plan
            for change in changes
        ):
            _apply(project, config, plan)
            return
    if not console.confirm("Proceed?"):
        return
    with locked_project() as (project, config):
        if _plan(project, config) != plan:
            msg = (
                "worktrees or main/'s files changed meanwhile; run update-locals again"
            )
            raise GitWtError(msg)
        _apply(project, config, plan)
