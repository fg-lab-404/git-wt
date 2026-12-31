# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt task``: one folder holding worktrees from several projects."""

import click

from git_wt.commands.task import add, list_cmd, new, remove
from git_wt.group import TabSummaryGroup


@click.group("task", cls=TabSummaryGroup)
def cli() -> None:
    """Work on several repos at once in one task folder.

    A task folder holds a worktree of each repo, named after the repo's project
    folder. task new and task add name each worktree's branch after the task
    folder, the way `git-wt add <name>` names it in that repo; `git-wt add <name>
    --task <dir>` names it after <name>. Run task add, task list, and task remove
    inside the task folder.
    """


for _module in (new, add, list_cmd, remove):
    cli.add_command(_module.cli)
