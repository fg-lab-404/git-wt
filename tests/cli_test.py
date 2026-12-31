# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for the ``git-wt -h`` command list."""

import click
from click.testing import CliRunner

from git_wt.cli import cli
from git_wt.errors import ExitCode


def _command_rows(runner: CliRunner) -> list[str]:
    result = runner.invoke(cli, ["-h"], env={"COLUMNS": "80"})
    assert result.exit_code == ExitCode.OK, result.output
    return result.output.split("Commands:\n", 1)[1].splitlines()


def test_help_lists_commands_in_order(runner: CliRunner) -> None:
    """Commands are in daily-use order, without the hidden hook command."""
    names = [row.split()[0] for row in _command_rows(runner)]
    assert names == [
        "clone",
        "add",
        "switch",
        "pull",
        "home",
        "list",
        "remove",
        "task",
        "status",
        "update-locals",
        "rename",
        "repair",
        "code-agent",
        "shell-init",
        "self",
    ]


def test_help_shows_full_descriptions_at_80_columns(runner: CliRunner) -> None:
    """Each description is the command's whole first help paragraph."""
    ctx = click.Context(cli)
    for row in _command_rows(runner):
        name, shown = row.split(maxsplit=1)
        command = cli.get_command(ctx, name)
        assert command is not None
        assert command.help is not None
        first_paragraph = " ".join(command.help.split("\n\n")[0].split())
        assert shown == first_paragraph, f"`git-wt -h` cuts the {name} description"
