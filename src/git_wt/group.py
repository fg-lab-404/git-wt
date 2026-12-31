# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""The click group class for git-wt's command groups."""

from typing import override

import click
from click.shell_completion import CompletionItem

_SHORT_HELP_LIMIT = 80


class TabSummaryGroup(click.Group):
    """A group whose TAB descriptions hold subcommand summaries up to 80 characters."""

    @override
    def shell_complete(
        self,
        ctx: click.Context,
        incomplete: str,
    ) -> list[CompletionItem]:
        """Complete as click does, with summaries up to ``_SHORT_HELP_LIMIT`` long."""
        items = super().shell_complete(ctx, incomplete)
        for item in items:
            command = self.get_command(ctx, item.value)
            if command is not None:
                item.help = command.get_short_help_str(_SHORT_HELP_LIMIT)
        return items
