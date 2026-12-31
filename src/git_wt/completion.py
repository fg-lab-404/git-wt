# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tab completion of worktree names.

Each TAB runs git-wt in a fresh process. Completion reads local git state only: it
takes no project lock, makes no network call, and prints nothing. Any failure means
no suggestions.
"""

import contextlib
import io

import click
from click.shell_completion import CompletionItem

from git_wt import console, shell, worktree
from git_wt.config import load_project_config
from git_wt.errors import GitWtError
from git_wt.log import logger
from git_wt.project import Project, find_project
from git_wt.worktree import Worktree

TAB_BUDGET = 0.5


def complete_worktree_ids(
    _ctx: click.Context,
    _param: click.Parameter,
    incomplete: str,
) -> list[CompletionItem]:
    """Complete a worktree NAME with the worktree IDs ``worktree_by_id`` resolves.

    When zsh lists them, each comes with its branch and local changes, lined up as
    ``git-wt list`` shows them. The changes are read within ``TAB_BUDGET`` seconds.
    """
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            candidates = _worktree_candidates(incomplete)
    except (GitWtError, OSError) as exc:
        logger.debug("worktree completion for %r failed: %s", incomplete, exc)
        return []
    worktree_ids = [worktree_id for worktree_id, _wt in candidates]
    if shell.completing() == "bash" or not _listed(worktree_ids, incomplete):
        return [CompletionItem(worktree_id) for worktree_id in worktree_ids]
    rows = console.align_columns_for_display(
        worktree.code_change_rows([wt for _id, wt in candidates], budget=TAB_BUDGET),
    )
    return [
        CompletionItem(worktree_id, help=row)
        for worktree_id, row in zip(worktree_ids, rows, strict=True)
    ]


def _listed(worktree_ids: list[str], incomplete: str) -> bool:
    """Return whether the shell lists ``worktree_ids``, which start with ``incomplete``.

    With one ID, or IDs that all go on with the same character, the shell inserts
    text instead of listing them.
    """
    following = {
        worktree_id[len(incomplete) : len(incomplete) + 1]
        for worktree_id in worktree_ids
    }
    return len(worktree_ids) > 1 and (len(following) > 1 or "" in following)


def _worktree_candidates(incomplete: str) -> list[tuple[str, Worktree]]:
    """Return the worktree ID to offer for each worktree that matches ``incomplete``.

    A worktree matches when one of its worktree IDs starts with ``incomplete``; that
    one is offered. With no such worktree, a single worktree with a worktree ID
    containing ``incomplete`` is offered by its first worktree ID.
    """
    project = find_project()
    worktrees = worktree.list_worktrees(project)
    worktree_ids = worktree.worktree_ids(project, worktrees, _template(project))
    matches: list[tuple[str, Worktree]] = []
    for wt, ids in worktree_ids.items():
        for worktree_id in ids:
            if worktree_id.startswith(incomplete):
                matches.append((worktree_id, wt))
                break
    if not matches:
        containing = [
            (ids[0], wt)
            for wt, ids in worktree_ids.items()
            if any(incomplete in worktree_id for worktree_id in ids)
        ]
        if len(containing) == 1:
            matches = containing
    return sorted(matches, key=lambda match: match[0])


def _template(project: Project) -> str | None:
    """Return the project's naming template, or ``None`` when the config is broken."""
    try:
        return load_project_config(project, warn_unknown=False).template
    except GitWtError:
        return None
