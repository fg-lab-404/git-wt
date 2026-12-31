# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt pull``."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt import change_requests
from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.external_clis import git as git_cli
from git_wt.project import Project
from tests.conftest import (
    FORK_PR_BRANCH,
    commit_files,
    git,
    make_worktree,
    publish_pull_request,
    write_files,
)

pytestmark = pytest.mark.usefixtures("in_main", "pr_gh")


def recorded_checkout(project: Project, branch: str) -> str:
    """Return the commit recorded as the checkout of the pull request on ``branch``."""
    key = git_cli.branch_config_key(branch, change_requests.OID_KEY)
    return git(project.main, "config", key).strip()


def test_pull_brings_a_rewritten_pull_request_in(
    project: Project,
    runner: CliRunner,
    origin: Path,
    pr_worktrees: tuple[Path, Path],
) -> None:
    """After the author rewrites PR 7, pull resets its branch to the new head."""
    path = pr_worktrees[0]
    old = git(path, "rev-parse", "HEAD").strip()
    new = publish_pull_request(origin, 7, {"fix.txt": "rewritten\n"})
    result = runner.invoke(cli, ["pull", "pr-7"])
    assert result.exit_code == ExitCode.OK, result.output
    assert f"Updated pr-7 to {new[:7]} (was {old[:7]})" in result.output
    assert git(path, "rev-parse", "HEAD").strip() == new
    assert (path / "fix.txt").read_text() == "rewritten\n"
    assert recorded_checkout(project, FORK_PR_BRANCH) == new
    assert runner.invoke(cli, ["remove", "pr-7"]).exit_code == ExitCode.OK


def test_pull_in_a_worktree_needs_no_name(
    runner: CliRunner,
    origin: Path,
    pr_worktrees: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inside a pull request's worktree, pull updates that worktree."""
    new = publish_pull_request(origin, 7, {"fix.txt": "rewritten\n"})
    monkeypatch.chdir(pr_worktrees[0])
    result = runner.invoke(cli, ["pull"])
    assert result.exit_code == ExitCode.OK, result.output
    assert git(pr_worktrees[0], "rev-parse", "HEAD").strip() == new


@pytest.mark.usefixtures("pr_worktrees")
def test_pull_when_up_to_date(runner: CliRunner) -> None:
    """A pull request that has not moved is left as it is."""
    result = runner.invoke(cli, ["pull", "7"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "pr-7 is up to date at" in result.output


def test_pull_keeps_local_changes_until_force(
    runner: CliRunner,
    origin: Path,
    pr_worktrees: tuple[Path, Path],
) -> None:
    """Uncommitted changes stop pull; --force discards them."""
    path = pr_worktrees[0]
    write_files(path, {"fix.txt": "mine\n"})
    new = publish_pull_request(origin, 7, {"fix.txt": "rewritten\n"})
    result = runner.invoke(cli, ["pull", "pr-7"])
    assert result.exit_code == ExitCode.GIT
    assert "has local changes" in result.output
    assert (path / "fix.txt").read_text() == "mine\n"
    result = runner.invoke(cli, ["pull", "pr-7", "--force"])
    assert result.exit_code == ExitCode.OK, result.output
    assert git(path, "rev-parse", "HEAD").strip() == new
    assert (path / "fix.txt").read_text() == "rewritten\n"


def test_pull_keeps_your_own_commits_until_force(
    runner: CliRunner,
    origin: Path,
    pr_worktrees: tuple[Path, Path],
) -> None:
    """A commit past the checkout that the pull request lacks stops pull."""
    path = pr_worktrees[0]
    commit_files(path, {"mine.txt": "mine\n"})
    new = publish_pull_request(origin, 7, {"fix.txt": "rewritten\n"})
    result = runner.invoke(cli, ["pull", "pr-7"])
    assert result.exit_code == ExitCode.FAILURE
    assert "has commits past its checkout; pass --force to discard them" in (
        result.output
    )
    result = runner.invoke(cli, ["pull", "pr-7", "--force"])
    assert result.exit_code == ExitCode.OK, result.output
    assert git(path, "rev-parse", "HEAD").strip() == new


def test_pull_accepts_commits_the_pull_request_holds(
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Commits past the checkout pass when the pull request holds the tip."""
    commit_files(pr_worktrees[0], {"more.txt": "more\n"})
    tip = git(pr_worktrees[0], "rev-parse", "HEAD").strip()
    monkeypatch.setenv("FAKE_GH_COMMITS", tip)
    result = runner.invoke(cli, ["pull", "pr-7"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "is in pull request #7" in result.output


def test_pull_needs_a_pull_request(project: Project, runner: CliRunner) -> None:
    """A worktree that holds no pull request points to git pull."""
    make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["pull", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "branch 'u/test/feat' holds no pull request" in result.output


def test_pull_outside_a_worktree_needs_a_name(runner: CliRunner) -> None:
    """From main/, pull needs to be told which worktree."""
    result = runner.invoke(cli, ["pull"])
    assert result.exit_code == ExitCode.USAGE
    assert "not inside a worktree; pass <name>" in result.output
