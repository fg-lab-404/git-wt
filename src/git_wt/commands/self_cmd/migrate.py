# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt self migrate``: update a project made by an older git-wt."""

import click

from git_wt import console, migration
from git_wt.locking import project_lock
from git_wt.log import logger
from git_wt.project import find_project


# git-wt self migrate
#   Applies each pending migration step without loading the config.
@click.command("migrate")
def cli() -> None:
    """Update a project made by an older git-wt to this version."""
    project = find_project(allow_moved=True)
    with project_lock(project):
        steps = migration.pending(project)
        if not steps:
            console.ok("Already up to date")
            return
        for step, problem in steps:
            logger.info("migrating: %s", problem)
            console.ok(step.apply(project))
