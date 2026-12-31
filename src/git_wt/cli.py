# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Command-line entry point. Subcommands are imported on first use."""

import importlib
import os
import shlex
import signal
import sys
from collections.abc import Mapping
from pathlib import Path
from types import FrameType
from typing import override

import click

from git_wt import console, log, proc, shell
from git_wt.errors import ExitCode, GitWtError
from git_wt.group import TabSummaryGroup

# `git-wt -h` lists the commands in this order.
LAZY_SUBCOMMANDS: Mapping[str, str] = {
    "clone": "clone",
    "add": "add",
    "switch": "switch",
    "pull": "pull",
    "home": "home",
    "list": "list_cmd",
    "remove": "remove",
    "task": "task",
    "status": "status",
    "update-locals": "update_locals",
    "rename": "rename",
    "repair": "repair",
    "code-agent": "code_agent",
    "shell-init": "shell_init",
    "self": "self_cmd",
    "hook": "hook",
}
# git sets these for its hooks and aliases; git-wt picks each repository by directory.
REPOSITORY_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_IMPLICIT_WORK_TREE",
    "GIT_COMMON_DIR",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_GRAFT_FILE",
    "GIT_SHALLOW_FILE",
    "GIT_PREFIX",
)


class LazyGroup(TabSummaryGroup):
    """A group whose subcommands live in modules imported on demand."""

    @override
    def list_commands(self, ctx: click.Context) -> list[str]:
        """Return the subcommand names in order."""
        return list(LAZY_SUBCOMMANDS)

    @override
    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        """Import the module behind ``cmd_name`` and return its ``cli`` object."""
        module = LAZY_SUBCOMMANDS.get(cmd_name)
        if module is None:
            return None
        command = importlib.import_module(f"git_wt.commands.{module}").cli
        if not isinstance(command, click.Command):
            msg = f"git_wt.commands.{module}.cli is not a click command"
            raise TypeError(msg)
        return command

    @override
    def make_context(
        self,
        info_name: str | None,
        args: list[str],
        parent: click.Context | None = None,
        **extra: object,
    ) -> click.Context:
        """Start a run, dropping git's repository variables first.

        Commands and tab completion both begin here; completion never reaches the
        group callback.
        """
        for name in REPOSITORY_ENV:
            os.environ.pop(name, None)
        return super().make_context(info_name, args, parent, **extra)

    @override
    def invoke(self, ctx: click.Context) -> object:
        """Run the command, mapping git-wt and filesystem errors to exit codes."""
        try:
            return super().invoke(ctx)
        except GitWtError as exc:
            console.error(str(exc))
            ctx.exit(exc.exit_code)
        except OSError as exc:
            console.error(str(exc))
            ctx.exit(ExitCode.FAILURE)


HELP = """Manage git worktrees in the following layout:

\b
<project-root>/
├── git-wt.toml                      # project config, written by clone
├── main/                            # full clone, canonical checkout
│   ├── .claude/settings.local.json  # hooks from: code-agent enable claude-code
│   └── tooling/git-wt.toml          # committed config; takes precedence
└── worktrees/
    ├── u/your-name/auth-refactor/
    ├── release/2.4.0/
    ├── pr/your-name/pr-1234-add-a-cool-feature/   # GitHub PRs
    └── mr/your-name/mr-1234-add-a-cool-feature/   # GitLab MRs
"""


@click.group(
    cls=LazyGroup,
    help=HELP,
    context_settings={"help_option_names": ["-h", "--help"]},
)
@click.version_option(package_name="git-wt")
def cli() -> None:
    """Manage git worktrees in a fixed project layout."""
    shell.claim_cd_file()


@cli.result_callback()
def _after_command(_result: object) -> None:
    """After a cd no shell function could run, print the line that loads one."""
    shell.suggest_integration()


def _cwd() -> str:
    try:
        return str(Path.cwd())
    except OSError:
        return "(unavailable)"


def _exit_on_signal(signum: int, _frame: FrameType | None) -> None:
    signal.pthread_sigmask(signal.SIG_BLOCK, proc.DEFERRED_SIGNALS)
    raise SystemExit(128 + signum)


def main() -> None:
    """Console-script entry point: set up logging and run the CLI.

    SIGTERM and SIGHUP exit through ``SystemExit``, so a create in progress still
    rolls back. Each TAB runs git-wt too; completion requests are logged only with
    ``GIT_WT_DEBUG=1``.
    """
    for signum in (signal.SIGTERM, signal.SIGHUP):
        if signal.getsignal(signum) is not signal.SIG_IGN:
            signal.signal(signum, _exit_on_signal)
    if shell.completing() is None:
        log.setup()
        log.logger.info("git-wt %s (cwd=%s)", shlex.join(sys.argv[1:]), _cwd())
    elif log.debugging():
        log.setup()
        words = os.environ.get("COMP_WORDS", "")
        log.logger.info("git-wt completing %r (cwd=%s)", words, _cwd())
    cli.main(complete_var=shell.COMPLETE_VAR)
