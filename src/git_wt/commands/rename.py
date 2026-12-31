# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt rename``: rename or move the project folder and update all links."""

import click
from click.shell_completion import CompletionItem

from git_wt import console, repair, shell
from git_wt.project import find_project


def _complete_target(
    _ctx: click.Context,
    _param: click.Parameter,
    incomplete: str,
) -> list[CompletionItem]:
    """Let the shell complete TARGET as a directory path."""
    return [CompletionItem(incomplete, type="dir")]


# git-wt rename <target>
#   Renames or moves the current git-wt project root to <target>, repairs its
#   worktree links, renames matching task folder worktrees when free, updates
#   affected task configs, and updates moved pull/merge request URLs.
#   A bare name (without `/` or leading `~`) renames the folder in place
#   alongside its current parent directory; a path containing `/` or starting
#   with `~` moves it there.
@click.command("rename")
@click.argument("target", shell_complete=_complete_target)
def cli(target: str) -> None:
    """Rename or move the project folder to TARGET.

    A bare name renames the project folder in its current parent directory; a
    path containing `/` or starting with `~` moves it there. Repairs worktree
    links, updates task folders and moved pull/merge request URLs, and moves the
    shell.
    """
    project = find_project()
    outcome = repair.rename_project(project, target)
    console.ok(
        f"Renamed {console.tilde_path(outcome.old_root)} "
        f"to {console.tilde_path(outcome.new_root)}",
    )
    outcome.repair.report()
    if outcome.moved_cwd is not None:
        shell.cd_or_hint(outcome.moved_cwd)
