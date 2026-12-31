# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt status``: project overview and code-agent hook state."""

from importlib.metadata import version

import click

from git_wt import agents, console, migration, worktree
from git_wt.agents import CodeAgent
from git_wt.config import load_project_config
from git_wt.errors import ConfigError, ExitCode, NotAProjectError
from git_wt.external_clis import git
from git_wt.project import (
    Project,
    detect_moved_project,
    find_project,
    moved_project_message,
)
from git_wt.utils import IntegrationState
from git_wt.worktree import Worktree


def _state_text(agent: CodeAgent, state: IntegrationState) -> str:
    if state is IntegrationState.ENABLED:
        return f"{console.CHECK} enabled"
    hint = f"run: git-wt code-agent enable {agent.cli_friendly_name}"
    return f"{console.CROSS} disabled ({hint})"


# git-wt status [-v]
#   Prints the project root, its worktrees, and whether each code agent is
#   connected to git-wt. -v also shows the config, versions, and worktrees.
@click.command("status")
@click.option(
    "--verbose",
    "-v",
    is_flag=True,
    help="Also show config, versions, and worktrees.",
)
def cli(*, verbose: bool) -> None:
    """Show the project, its worktrees, and code-agent hook state."""
    try:
        project = find_project(allow_moved=True)
    except NotAProjectError as exc:
        console.echo(str(exc), err=True)
        raise click.exceptions.Exit(ExitCode.FAILURE) from None
    worktrees = worktree.list_worktrees(project)
    console.echo(f"Project: {project.root}")
    console.echo(f"Worktrees: {len(worktrees)}")
    moved = detect_moved_project(project)
    if moved is not None:
        console.warn(moved_project_message(project, moved))
    problem = git.origin_head_problem(project.main)
    if problem is not None:
        console.warn(f"{problem} ({git.SET_HEAD_HINT})")
    for _step, outdated in migration.pending(project):
        console.warn(outdated)
    if project.local_config_shadowed():
        console.warn(_shadowed_config_warning(project))
    console.echo()
    detected = agents.detected(project)
    if not detected:
        console.echo("Code agents: none detected")
    else:
        console.echo("Code agents:")
        width = max(len(agent.cli_friendly_name) for agent in detected)
        for agent in detected:
            try:
                state = _state_text(agent, agent.state(project))
            except ConfigError as exc:
                state = f"{console.WARNING} unreadable: {exc}"
            console.echo(
                f"  {agent.cli_friendly_name.ljust(width)}  "
                f"worktree support: {agent.worktree_support}  {state}",
            )
    if verbose:
        _verbose(project, worktrees)


def _shadowed_config_warning(project: Project) -> str:
    """Describe the root config that the committed config hides, and the fix."""
    local = project.local_config_path
    return (
        f"{console.tilde_path(local)} is ignored while "
        f"{console.tilde_path(project.shared_config_path)} is committed (move the "
        f"settings you need into it, then run: rm {console.shell_path(local)})"
    )


def _verbose(project: Project, worktrees: list[Worktree]) -> None:
    config = load_project_config(project)
    path = project.config_path()
    console.echo()
    console.echo(f"Config: {path or 'none (built-in defaults)'}")
    console.echo(f"  naming.template = {config.template}")
    console.echo(f"  manifest.copy = {list(config.copy)}")
    console.echo(f"  manifest.exclude = {list(config.exclude)}")
    console.echo(f"  hooks.post_create = {list(config.post_create)}")
    console.echo(f"  hooks.pre_remove = {list(config.pre_remove)}")
    console.echo(f"  hooks.post_update_locals = {list(config.post_update_locals)}")
    console.echo(f"  provider.type = {config.provider}")
    console.echo()
    console.echo(f"git-wt {version('git-wt')}; {git.version()}")
    if worktrees:
        console.echo()
        console.echo("Worktrees:")
        for wt in worktrees:
            console.echo(f"  {wt.path}  {wt.label}")
