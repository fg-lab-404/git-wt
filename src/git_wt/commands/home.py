# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt home``: move the shell to main/."""

import click

from git_wt import console, shell
from git_wt.project import find_project


# git-wt home
#   Without the shell integration, prints the cd to run.
@click.command("home")
def cli() -> None:
    """Move the shell to main/ from anywhere in the project."""
    project = find_project(allow_moved=True)
    if not shell.request_cd(project.main):
        console.echo(f"cd {console.shell_path(project.main)}")
