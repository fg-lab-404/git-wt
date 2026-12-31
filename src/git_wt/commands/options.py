# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Click decorators that three or more commands share."""

import click

from git_wt.worktree import BranchSourceType

CLICK_OPTION_SKIP_POST_CREATE_HOOKS = click.option(
    "--no-hooks",
    is_flag=True,
    help="Skip the post_create hooks.",
)
CLICK_OPTION_BRANCH_FROM_REMOTE = click.option(
    "--remote",
    "-r",
    "source_type",
    flag_value=BranchSourceType.REMOTE,
    default=BranchSourceType.LOCAL,
    help="Take the branch from a remote.",
)
