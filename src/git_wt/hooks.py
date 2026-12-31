# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Run the shell commands configured under ``[hooks]``."""

import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from git_wt import console, proc, task
from git_wt.errors import HookError
from git_wt.log import logger
from git_wt.project import Project

VIRTUAL_ENV = "VIRTUAL_ENV"
DROPPED_VARIABLES = frozenset({VIRTUAL_ENV, "VIRTUAL_ENV_PROMPT"})


@dataclass(frozen=True)
class HookContext:
    """The worktree a hook runs in.

    Attributes:
        project: The project the worktree belongs to.
        worktree: The worktree's folder.
        branch: The branch checked out there, or ``None`` when detached.

    """

    project: Project
    worktree: Path
    branch: str | None

    @property
    def name(self) -> str:
        """Return the worktree's path under ``worktrees/``, or its directory name.

        A task folder's worktree is ``<task folder name>/<directory name>``.
        """
        member_of = task.worktree_task(self.project, self.worktree)
        if member_of is not None:
            return f"{member_of.path.name}/{self.worktree.name}"
        return self.project.worktree_name(self.worktree) or self.worktree.name

    def env(self, hook: str) -> dict[str, str]:
        """Return the environment for ``hook``.

        It is git-wt's environment plus the ``GIT_WT_*`` variables, without an
        active virtualenv.
        """
        inherited = {
            key: value
            for key, value in os.environ.items()
            if key not in DROPPED_VARIABLES
        }
        venv = os.environ.get(VIRTUAL_ENV, "")
        if venv and "PATH" in inherited:
            venv_bin = Path(venv) / "bin"
            inherited["PATH"] = os.pathsep.join(
                entry
                for entry in inherited["PATH"].split(os.pathsep)
                if Path(entry) != venv_bin
            )
        return {
            **inherited,
            "GIT_WT_PROJECT_ROOT": str(self.project.root),
            "GIT_WT_MAIN": str(self.project.main),
            "GIT_WT_WORKTREE": str(self.worktree),
            "GIT_WT_WORKTREE_NAME": self.name,
            "GIT_WT_BRANCH": self.branch or "",
            "GIT_WT_HOOK": hook,
        }


def run(hook: str, commands: Sequence[str], ctx: HookContext) -> None:
    """Run ``commands`` in order via ``bash -c``; raise on the first failure."""
    if not commands:
        return
    env = ctx.env(hook)
    started = time.monotonic()
    total = len(commands)
    console.echo(f"{console.STEP} Running {hook} hooks:")
    for index, command in enumerate(commands, start=1):
        console.echo()
        console.echo(f"  [{index}/{total}] $ {command}")
        logger.info("%s [%d/%d] start: %s", hook, index, total, command)
        step_started = time.monotonic()
        try:
            returncode = proc.stream(["bash", "-c", command], cwd=ctx.worktree, env=env)
        except OSError as exc:
            msg = f"{hook} hook [{index}/{total}] could not start: {exc}"
            raise HookError(msg) from exc
        logger.info(
            "%s [%d/%d] exit %d (%.1fs)",
            hook,
            index,
            total,
            returncode,
            time.monotonic() - step_started,
        )
        if returncode != 0:
            msg = f"{hook} hook [{index}/{total}] exited {returncode}: {command}"
            raise HookError(msg)
    console.echo()
    console.ok(f"{hook} hooks complete ({time.monotonic() - started:.0f}s)")


def run_tolerant(
    hook: str,
    commands: Sequence[str],
    ctx: HookContext,
    *,
    note: str,
) -> None:
    """Run hooks whose failure warns with ``note`` but never blocks the caller."""
    try:
        run(hook, commands, ctx)
    except HookError as exc:
        console.warn(f"{exc} ({note})")
