# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Check and create a task's member worktrees, for ``task new`` and ``task add``."""

import unicodedata
from collections.abc import Sequence
from pathlib import Path

from git_wt import console, worktree
from git_wt.config import load_project_config
from git_wt.errors import GitWtError, NotAProjectError
from git_wt.locking import locked_project
from git_wt.project import Project, canonical_path_on_disk, find_project
from git_wt.task import Task
from git_wt.worktree import BranchSourceType, CreationOptions


def task_creation_pre_validate(
    paths: Sequence[Path],
    into: Task,
    source_type: BranchSourceType,
) -> list[Project]:
    """Check that each path can get a worktree in task ``into``; return the projects.

    Nothing is created or fetched. The first problem raises an error.

    For the task folder ``tasks/dark-mode``, whose topic is ``dark-mode``:

    api, web                          ->  [api, web]
    api, api                          ->  [api] (a repeat counts once)
    notes (no git-wt project)         ->  error
    a/app, b/app                      ->  error (both need tasks/dark-mode/app)
    api (tasks/dark-mode/api exists)  ->  error (the path is taken)
    api (branch used by a worktree)   ->  error (the branch is busy)
    api, REMOTE (branch busy)         ->  [api] (the branch is known only after
                                          the fetch, so only the path is checked)

    For the task folder ``tasks/pr-7``:

    api                               ->  error (``pr-7`` reads as a pull/merge request)
    """
    topic = into.topic
    projects: dict[str, Project] = {}
    for path in paths:
        try:
            project = find_project(canonical_path_on_disk(path))
        except NotAProjectError:
            msg = f"{path}: not inside a git-wt managed project"
            raise GitWtError(msg) from None
        place = into.member_path(project)
        # Names that differ only in case or Unicode form can be one folder.
        name = unicodedata.normalize("NFC", place.name).casefold()
        first = projects.setdefault(name, project)
        if first != project:
            msg = f"{first.root} and {project.root} would share {place}"
            raise GitWtError(msg)
    for project in projects.values():
        place = into.member_path(project)
        config = load_project_config(project, warn_unknown=False)
        try:
            branch = worktree.branch_without_network(
                project,
                config,
                topic,
                source_type,
            )
            worktree.require_place_and_branch_free(project, place, branch)
        except GitWtError as exc:
            msg = f"{place.name}: {exc}"
            raise type(exc)(msg) from exc
    return list(projects.values())


def create_members(
    into: Task,
    projects: Sequence[Project],
    source_type: BranchSourceType,
    *,
    run_hooks: bool,
) -> list[str]:
    """Create each project's worktree in the task; return the folders that failed.

    The caller holds the task lock.
    """
    options = CreationOptions(source_type, in_task=into, run_hooks=run_hooks)
    failed: list[str] = []
    for project in projects:
        name = into.member_path(project).name
        try:
            with locked_project(project.root) as (locked, config):
                created = worktree.create(locked, config, into.topic, options)
        except (GitWtError, OSError) as exc:
            console.fail(f"{name}: {exc}")
            failed.append(name)
            continue
        created.report_created()
    return failed
