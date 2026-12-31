# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt hook``: entry points code agents invoke to create, set up, and remove."""

import contextlib
import json
import sys
from collections.abc import Generator
from pathlib import Path
from typing import override

import click

from git_wt import worktree
from git_wt.config import ProjectConfig
from git_wt.errors import GitWtError
from git_wt.external_clis import git
from git_wt.group import TabSummaryGroup
from git_wt.locking import locked_project
from git_wt.log import logger
from git_wt.project import Project
from git_wt.worktree import BranchSourceType, CreationOptions, RemovalOptions, Worktree


def _payload() -> dict[str, object]:
    try:
        data = json.loads(sys.stdin.read())
    except json.JSONDecodeError as exc:
        msg = f"invalid JSON on stdin: {exc}"
        raise GitWtError(msg) from exc
    if not isinstance(data, dict):
        msg = "expected a JSON object on stdin"
        raise GitWtError(msg)
    return {key: value for key, value in data.items() if isinstance(key, str)}


def _field(payload: dict[str, object], key: str) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        msg = f"hook payload is missing '{key}'"
        raise GitWtError(msg)
    return value


def _registered(project: Project, path: Path) -> Worktree:
    found = worktree.worktree_at_path(project, path)
    if found is None:
        msg = f"{path} is not a worktree of {project.main}"
        raise GitWtError(msg)
    return found


@contextlib.contextmanager
def _session(start: Path) -> Generator[tuple[Project, ProjectConfig]]:
    """Lock and load the project at ``start`` with stdout diverted to stderr."""
    with contextlib.redirect_stdout(sys.stderr), locked_project(start) as session:
        yield session


class _HookGroup(TabSummaryGroup):
    """Hook commands exit 0 or 1: every git-wt error becomes a plain exit 1."""

    @override
    def invoke(self, ctx: click.Context) -> object:
        """Run the hook, flattening a git-wt error's exit code to 1."""
        try:
            return super().invoke(ctx)
        except GitWtError as exc:
            raise GitWtError(str(exc)) from exc


@click.group("hook", cls=_HookGroup, hidden=True)
def cli() -> None:
    """Serve code-agent worktree hooks (internal)."""


# git-wt hook worktree-create   (JSON {"name", "cwd"} on stdin)
#   Called by the code agent to make its worktree (for example, Claude Code's
#   WorktreeCreate hook).
#   Creates a new worktree for "name" in the project containing "cwd" and prints
#   its path on stdout. A name that already has a worktree is an error. A
#   pull/merge request reference such as pr-1234 or mr-1234 checks it out; for
#   one from a fork, your post_create hooks are skipped.
@cli.command("worktree-create")
def worktree_create() -> None:
    """Create the payload's worktree; print its path on stdout."""
    payload = _payload()
    name = _field(payload, "name")
    cwd = Path(_field(payload, "cwd"))
    logger.info("worktree-create payload: name=%s cwd=%s", name, cwd)
    with _session(cwd) as (project, config):
        created = worktree.create(
            project,
            config,
            name,
            CreationOptions(BranchSourceType.ANY),
        )
    if created.skipped_post_create_hooks:
        created.note_skipped_hooks()
    click.echo(str(created.path))


# git-wt hook worktree-setup   (run from inside the worktree)
#   Called by the code agent after it has made a worktree itself.
#   Runs git-wt's setup (check out submodules, copy manifest files, post_create
#   hooks) for the worktree at the current directory. Prints nothing on stdout.
@cli.command("worktree-setup")
def worktree_setup() -> None:
    """Set up the agent-made worktree at the working directory; stdout stays empty."""
    cwd = Path.cwd()
    logger.info("worktree-setup: cwd=%s", cwd)
    with _session(cwd) as (project, config):
        worktree.setup(project, config, _registered(project, git.toplevel(cwd)))


# git-wt hook worktree-remove   (JSON {"worktree_path"} on stdin)
#   Called by the code agent when it is done with a worktree.
#   Removes the worktree at "worktree_path". Exits 1 when `git-wt remove` would
#   refuse to delete commits there: on the branch (on no remote, and for a
#   pull/merge request's branch also past its checkout and not in the PR/MR),
#   on a detached HEAD, or in a submodule. The agent then keeps the worktree.
#   Prints nothing on stdout.
@cli.command("worktree-remove")
def worktree_remove() -> None:
    """Remove the payload's worktree; stdout stays empty.

    Commits that ``git-wt remove`` refuses to delete, whether on the branch, on a
    detached HEAD, or in a submodule, make the hook fail, so the code agent keeps
    the worktree.
    """
    path = Path(_field(_payload(), "worktree_path"))
    logger.info("worktree-remove payload: worktree_path=%s", path)
    with _session(path) as (project, config):
        wt = _registered(project, path)
        worktree.remove(project, config, wt, RemovalOptions(force=True))
