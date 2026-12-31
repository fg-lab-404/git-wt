# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt code-agent``: connect a code agent's worktrees to git-wt."""

import sys
from pathlib import Path

import click

from git_wt import console, proc
from git_wt.agents import BY_NAME, CodeAgent
from git_wt.group import TabSummaryGroup
from git_wt.log import logger
from git_wt.project import find_project
from git_wt.utils import ActionOutcome

AGENT_NAMES = click.Choice(sorted(BY_NAME))


def binary_path() -> Path:
    """Return the absolute path of the running git-wt executable, symlinks kept."""
    argv0 = Path(sys.argv[0])
    if argv0.name == "git-wt" and argv0.is_file():
        return argv0.absolute()
    missing = "git-wt is not on PATH; install it, or pass --use-path"
    return Path(proc.executable("git-wt", missing)).absolute()


def _report(agent: CodeAgent, outcome: ActionOutcome) -> None:
    line = f"{agent.cli_friendly_name}: {outcome.message}"
    logger.info(line)
    if outcome.changed:
        console.ok(line)
    else:
        console.echo(line)
    for note in outcome.notes:
        console.note(note)


@click.group("code-agent", cls=TabSummaryGroup)
def cli() -> None:
    """Connect a code agent's worktrees to git-wt."""


# git-wt code-agent enable <agent> [--use-path]
#   Configures the agent so git-wt creates, sets up, and removes its worktrees.
#   --use-path configures the agent with the bare `git-wt` command.
@cli.command("enable")
@click.argument("agent", type=AGENT_NAMES)
@click.option(
    "--use-path",
    is_flag=True,
    help="Write the bare `git-wt` command.",
)
def enable(agent: str, *, use_path: bool) -> None:
    """Have the code agent get its worktrees from git-wt."""
    project = find_project(allow_moved=True)
    code_agent = BY_NAME[agent]
    command = "git-wt" if use_path else str(binary_path())
    _report(code_agent, code_agent.enable(project, command=command))


# git-wt code-agent disable <agent>
#   Removes the git-wt configuration from the agent and leaves its other settings.
@cli.command("disable")
@click.argument("agent", type=AGENT_NAMES)
def disable(agent: str) -> None:
    """Disconnect the code agent from git-wt; its other settings stay."""
    code_agent = BY_NAME[agent]
    _report(code_agent, code_agent.disable(find_project(allow_moved=True)))
