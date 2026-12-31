# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for the worktree helpers in ``git_wt.worktree``."""

import shutil
from pathlib import Path

import pytest

from git_wt import worktree
from git_wt.config import load_project_config
from git_wt.errors import GitError, GitWtError
from git_wt.external_clis import git as git_cli
from git_wt.external_clis.git import StatusCounts
from git_wt.project import Project
from tests.conftest import (
    FORK_PR_BRANCH,
    SAME_REPO_PR_BRANCH,
    git,
    make_agent_worktree,
    make_task,
    make_task_member,
    make_worktree,
    write_files,
)

TEMPLATE = "u/{git_user_first_name}/{topic}"


def test_worktree_at_path_matches_a_path_in_another_unicode_form(
    project: Project,
    tmp_path: Path,
) -> None:
    """A folder named in NFD, as Finder names accented folders, still matches."""
    folder = tmp_path / "e\u0301"
    make_worktree(project, "u/test/feat", folder / "proj")
    assert worktree.worktree_at_path(project, folder / "proj") is not None


def _worktree_ids(project: Project) -> dict[Path, tuple[str, ...]]:
    """Return ``worktree_ids`` for ``project``, keyed by resolved path."""
    worktrees = worktree.list_worktrees(project)
    worktree_ids = worktree.worktree_ids(project, worktrees, TEMPLATE)
    return {wt.path.resolve(): found for wt, found in worktree_ids.items()}


def test_worktree_ids_keeps_reachable_worktrees(project: Project) -> None:
    """Only worktrees a name resolves to are listed.

    A top-level branch also goes by its bare name, unless a worktree is on the
    template's branch for that name.
    """
    feat = make_worktree(project, "u/test/feat")
    other = make_worktree(project, "u/alice/x")
    develop = make_worktree(project, "develop")
    make_worktree(project, "u/test/release")
    make_worktree(project, "release")
    make_agent_worktree(project, project.root)
    assert _worktree_ids(project) == {
        feat.resolve(): ("feat", "u/test/feat"),
        other.resolve(): ("u/alice/x",),
        develop.resolve(): ("develop",),
        project.worktree_path("u/test/release").resolve(): (
            "release",
            "u/test/release",
        ),
    }


@pytest.mark.usefixtures("pr_worktrees")
def test_every_worktree_id_finds_its_worktree(
    project: Project,
    tmp_path: Path,
) -> None:
    """Each worktree ID a worktree is offered by resolves back to that worktree."""
    for branch in ("u/test/feat", "u/test/7", "release/2.4.0", "develop"):
        make_worktree(project, branch)
    make_task_member(make_task(tmp_path / "fix-login"), project, "u/test/fix-login")
    config = load_project_config(project)
    worktrees = worktree.list_worktrees(project)
    worktree_ids = worktree.worktree_ids(project, worktrees, config.template)
    assert set(worktree_ids) == set(worktrees)
    for wt, offered in worktree_ids.items():
        for worktree_id in offered:
            assert worktree.worktree_by_id(project, config, worktree_id) == wt, (
                worktree_id
            )


@pytest.mark.usefixtures("pr_worktrees")
@pytest.mark.parametrize(
    ("branch", "worktree_id", "what"),
    [
        (FORK_PR_BRANCH, "7", "pull request #7"),
        (SAME_REPO_PR_BRANCH, "gh/bob/8/head", "gh/bob/8/head"),
    ],
)
def test_worktree_by_id_refuses_a_pull_request_two_worktrees_hold(
    project: Project,
    branch: str,
    worktree_id: str,
    what: str,
) -> None:
    """A pull request whose branch was copied and checked out twice selects neither."""
    git(project.main, "branch", "-c", branch, "copy")
    git(
        project.main,
        "worktree",
        "add",
        "-q",
        str(project.worktrees_dir / "copy"),
        "copy",
    )
    config = load_project_config(project)
    with pytest.raises(GitWtError, match=f"several worktrees hold {what}: "):
        worktree.worktree_by_id(project, config, worktree_id)


def test_worktree_ids_identify_task_worktrees_by_their_branch(
    project: Project,
    tmp_path: Path,
) -> None:
    """A task worktree is identified by the branch it has checked out."""
    member = make_task_member(
        make_task(tmp_path / "fix-login"),
        project,
        "u/test/fix-login",
    )
    git(member, "switch", "-q", "-c", "u/test/other")
    assert _worktree_ids(project) == {member.resolve(): ("other", "u/test/other")}


def test_worktree_ids_prefers_the_layout_worktree(
    project: Project,
    tmp_path: Path,
) -> None:
    """A task worktree is left out when worktrees/ has a folder for its branch."""
    layout = make_worktree(project, "u/test/fix-login")
    git(layout, "switch", "-q", "-c", "u/test/side")
    member = make_task(tmp_path / "fix-login") / project.root.name
    git(project.main, "worktree", "add", "-q", str(member), "u/test/fix-login")
    assert _worktree_ids(project) == {
        layout.resolve(): ("fix-login", "u/test/fix-login"),
    }


def test_code_change_rows_read_each_worktree(project: Project) -> None:
    """Each worktree gets its branch and its own counts, in the order given."""
    dirty = make_worktree(project, "u/test/feat")
    make_worktree(project, "release/2.4.0")
    write_files(dirty, {"README.md": "changed\n", "staged.txt": "x"})
    git(dirty, "add", "staged.txt")
    write_files(dirty, {"untracked.txt": "y"})
    rows = worktree.code_change_rows(worktree.list_worktrees(project))
    assert dict(rows) == {"u/test/feat": "+1 ~1 ?1", "release/2.4.0": "clean"}


def test_code_change_rows_mark_a_missing_directory(project: Project) -> None:
    """A worktree whose directory is gone is marked missing."""
    shutil.rmtree(make_worktree(project, "u/test/feat"))
    rows = worktree.code_change_rows(worktree.list_worktrees(project))
    assert rows == [("u/test/feat", "missing")]


@pytest.mark.usefixtures("status_forbidden")
def test_code_change_rows_spent_budget_runs_no_git(project: Project) -> None:
    """With no time left, cells stay empty and git is never asked."""
    make_worktree(project, "u/test/feat")
    rows = worktree.code_change_rows(worktree.list_worktrees(project), budget=0)
    assert rows == [("u/test/feat", "")]


def test_code_change_rows_leave_a_failed_status_empty(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed or timed-out status gives an empty cell, not an error."""

    def failing_status(*_args: object, **_kwargs: object) -> StatusCounts:
        msg = "git status timed out"
        raise GitError(msg)

    make_worktree(project, "u/test/feat")
    monkeypatch.setattr(git_cli, "status_counts", failing_status)
    rows = worktree.code_change_rows(worktree.list_worktrees(project))
    assert rows == [("u/test/feat", "")]
