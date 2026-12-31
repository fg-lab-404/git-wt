# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt self``: commands about git-wt itself."""

import click

from git_wt.commands.self_cmd import migrate, update
from git_wt.group import TabSummaryGroup


@click.group("self", cls=TabSummaryGroup)
def cli() -> None:
    """Manage the git-wt tool itself and its utilities."""


for _module in (migrate, update):
    cli.add_command(_module.cli)
