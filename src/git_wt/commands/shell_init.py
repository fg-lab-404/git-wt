# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt shell-init``: print the shell functions and completion for zsh or bash."""

import shlex

import click

from git_wt import console
from git_wt.shell import COMPLETION_FILES, FUNCTIONS_FILE, RC_FILES, TEMP_DIR_MARK
from git_wt.tempdir import TEMP_DIR

SHELLS = tuple(RC_FILES)


def script(shell: str) -> str:
    """Return the shell functions, set to git-wt's temp directory, and completion."""
    functions = FUNCTIONS_FILE.read_text(encoding="utf-8").replace(
        TEMP_DIR_MARK,
        shlex.quote(str(TEMP_DIR.path)),
    )
    completion = COMPLETION_FILES[shell].read_text(encoding="utf-8")
    return f"{functions}\n{completion.strip()}"


# git-wt shell-init <bash|zsh>
#   Prints the shell functions and tab completion for the shell.
#   Load it with: eval "$(git-wt shell-init zsh)"
@click.command("shell-init")
@click.argument("shell", type=click.Choice(SHELLS))
def cli(shell: str) -> None:
    """Print the shell integration for SHELL.

    Load it from the shell's rc file with: eval "$(git-wt shell-init zsh)"
    """
    console.echo(script(shell))
