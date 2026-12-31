# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for moved-project detection and ``git-wt repair``."""

import contextlib
import errno
import json
import os
import shutil
import socket
import sys
import tempfile
from collections.abc import Generator
from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt import change_requests, locking, repair, task
from git_wt.cli import cli
from git_wt.errors import ExitCode, GitWtError
from git_wt.external_clis import git as git_cli
from git_wt.project import Project
from git_wt.providers import github
from git_wt.shell import COMPLETE_VAR
from tests.conftest import (
    FORK_PR_BRANCH,
    branch_of,
    copy_project,
    git,
    make_agent_worktree,
    make_pr_worktree,
    make_task,
    make_task_member,
    make_worktree,
    publish_pull_request,
    same_path,
    write_files,
    write_script,
)
from tests.rename_test import REDIRECT_GH, assert_link_format


def _common_dir(path: Path) -> Path:
    """Return the resolved git common directory for ``path``."""
    return (path / git(path, "rev-parse", "--git-common-dir").strip()).resolve()


@pytest.mark.parametrize(
    "args",
    [
        ["list"],
        ["add", "new-feat"],
        ["switch", "feat"],
        ["remove", "feat"],
        ["remove", "--merged"],
        ["pull", "feat"],
        ["update-locals", "--dry-run"],
        ["rename", "again"],
    ],
)
@pytest.mark.parametrize("recorded_root", [True, False])
def test_moved_project_blocks_git_wt_commands(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
    *,
    recorded_root: bool,
) -> None:
    """Every worktree command stops and prompts git-wt repair after a manual move."""
    make_worktree(project, "u/test/feat")
    if recorded_root:
        project.record_root()
    moved = project.root.parent / "moved"
    project.root.rename(moved)
    monkeypatch.chdir(moved / "main")
    result = runner.invoke(cli, args)
    assert result.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in result.output


def test_moved_project_blocks_task_creation_and_hooks(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task new/add and code-agent hooks also stop when a project moved."""
    project.record_root()
    moved = tmp_path / "moved"
    project.root.rename(moved)
    task_res = runner.invoke(
        cli,
        ["task", "new", str(tmp_path / "tasks" / "t1"), str(moved)],
    )
    assert task_res.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in task_res.output

    monkeypatch.chdir(moved / "main")
    payload = json.dumps({"name": "agent-feat", "cwd": str(moved / "main")})
    hook_res = runner.invoke(cli, ["hook", "worktree-create"], input=payload)
    assert hook_res.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in hook_res.output


def test_moved_project_allows_safe_commands_and_silent_completion(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Safe commands stay usable on a moved project; completion returns empty."""
    make_worktree(project, "u/test/feat")
    (project.main / ".claude").mkdir()
    project.record_root()
    moved = project.root.parent / "moved"
    project.root.rename(moved)
    monkeypatch.chdir(moved / "worktrees" / "u" / "test" / "feat")

    home_res = runner.invoke(cli, ["home"])
    assert home_res.exit_code == ExitCode.OK, home_res.output
    assert same_path(cd_file.read_text(), moved / "main")

    status_res = runner.invoke(cli, ["status"])
    assert status_res.exit_code == ExitCode.OK, status_res.output
    assert "git-wt repair" in status_res.output

    migrate_res = runner.invoke(cli, ["self", "migrate"])
    assert migrate_res.exit_code == ExitCode.OK, migrate_res.output

    enable_res = runner.invoke(
        cli,
        ["code-agent", "enable", "claude-code", "--use-path"],
    )
    assert enable_res.exit_code == ExitCode.OK, enable_res.output
    disable_res = runner.invoke(cli, ["code-agent", "disable", "claude-code"])
    assert disable_res.exit_code == ExitCode.OK, disable_res.output

    comp_res = runner.invoke(
        cli,
        env={
            COMPLETE_VAR: "bash_complete",
            "COMP_WORDS": "git-wt switch ",
            "COMP_CWORD": "2",
        },
        complete_var=COMPLETE_VAR,
    )
    assert comp_res.exit_code == ExitCode.OK
    assert comp_res.stdout.strip() == ""
    assert comp_res.stderr == ""


def test_repair_fixes_moved_absolute_project_and_is_idempotent(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repair fixes pre-existing projects, tasks, and reruns cleanly."""
    make_worktree(project, "u/test/feat")
    folder = make_task(tmp_path / "tasks" / "fix")
    make_task_member(folder, project, "u/test/fix")
    moved = Project(tmp_path / "new-name")
    project.root.rename(moved.root)

    monkeypatch.chdir(moved.main)
    result = runner.invoke(cli, ["repair"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Repaired 2 worktree(s)" in result.output
    assert branch_of(moved.worktree_path("u/test/feat")) == "u/test/feat"
    assert not (folder / "proj").exists()
    assert branch_of(folder / "new-name") == "u/test/fix"
    assert_link_format(
        moved.main / ".git" / "worktrees" / "feat",
        moved.worktree_path("u/test/feat"),
        relative=False,
    )
    assert_link_format(
        moved.main / ".git" / "worktrees" / "proj",
        folder / "new-name",
        relative=False,
    )
    updated_task = task.task_at(folder)
    assert updated_task is not None
    assert [p.resolve() for p in updated_task.projects] == [moved.root.resolve()]

    listed = runner.invoke(cli, ["list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    assert "feat" in listed.stdout
    assert "fix" in listed.stdout
    assert "missing" not in listed.stdout

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_repair_fixes_cross_depth_move_with_relative_worktrees(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cloned project moved to a different directory depth still recovers tasks."""
    root = tmp_path / "app"
    cloned = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert cloned.exit_code == ExitCode.OK, cloned.output
    git(root / "main", "config", "user.name", "Test User")
    monkeypatch.chdir(root / "main")
    assert runner.invoke(cli, ["add", "feat"]).exit_code == ExitCode.OK
    folder = tmp_path / "tasks" / "fix"
    assert (
        runner.invoke(cli, ["task", "new", str(folder), str(root)]).exit_code
        == ExitCode.OK
    )
    raw_gitdir = (root / "main" / ".git" / "worktrees" / "app" / "gitdir").read_text()
    assert not Path(raw_gitdir.strip()).is_absolute()

    deeper = tmp_path / "nested" / "deep"
    deeper.mkdir(parents=True)
    moved = Project(deeper / "new-app")
    root.rename(moved.root)

    monkeypatch.chdir(moved.main)
    blocked = runner.invoke(cli, ["list"])
    assert blocked.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in blocked.output

    repaired = runner.invoke(cli, ["repair"])
    assert repaired.exit_code == ExitCode.OK, repaired.output
    assert branch_of(moved.worktree_path("u/test/feat")) == "u/test/feat"
    assert branch_of(folder / "new-app") == "u/test/fix"
    assert_link_format(
        moved.main / ".git" / "worktrees" / "feat",
        moved.worktree_path("u/test/feat"),
        relative=True,
    )
    assert_link_format(
        moved.main / ".git" / "worktrees" / "app",
        folder / "new-app",
        relative=True,
    )
    updated_task = task.task_at(folder)
    assert updated_task is not None
    assert [p.resolve() for p in updated_task.projects] == [moved.root.resolve()]

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


def test_repair_works_from_inside_broken_internal_worktree(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running repair from inside a broken moved worktree repairs the whole project."""
    make_worktree(project, "u/test/feat")
    moved = Project(tmp_path / "moved")
    project.root.rename(moved.root)
    wt = moved.worktree_path("u/test/feat")
    monkeypatch.chdir(wt)
    result = runner.invoke(cli, ["repair"])
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(wt) == "u/test/feat"


def test_deleted_worktree_or_moved_task_does_not_trigger_moved_project_guard(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deleting a worktree or moving a task folder does not block project commands."""
    gone = make_worktree(project, "u/test/gone")
    folder = make_task(tmp_path / "tasks" / "fix")
    make_task_member(folder, project, "u/test/fix")
    shutil.rmtree(gone)
    folder.rename(tmp_path / "tasks" / "fix-v2")

    monkeypatch.chdir(project.main)
    listed = runner.invoke(cli, ["list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    assert "missing" in listed.stdout


def test_repair_inside_moved_task_folder(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repair inside a moved task folder re-links intact projects and warns on moved."""
    folder = make_task(tmp_path / "tasks" / "fix")
    make_task_member(folder, project, "u/test/fix")
    write_files(folder / "proj", {"wip.txt": "wip\n"})

    moved_task = folder.rename(tmp_path / "tasks" / "fix-v2")
    monkeypatch.chdir(moved_task)

    result = runner.invoke(cli, ["repair"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Repaired proj" in result.output
    assert branch_of(moved_task / "proj") == "u/test/fix"

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output

    # When a project itself moved (external-only, no recorded root), it is blocked
    # until repaired, and repair renames the task subfolder and replaces the root.
    make_task_member(moved_task, other_project, "u/test/fix-v2")
    other_moved = tmp_path / "other-moved"
    other_project.root.rename(other_moved)
    warned = runner.invoke(cli, ["repair"])
    assert warned.exit_code == ExitCode.OK, warned.output
    assert "other: project moved or missing" in warned.output

    monkeypatch.chdir(other_moved / "main")
    blocked = runner.invoke(cli, ["list"])
    assert blocked.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in blocked.output

    assert runner.invoke(cli, ["repair"]).exit_code == ExitCode.OK
    assert not (moved_task / "other").exists()
    assert branch_of(moved_task / "other-moved") == "u/test/fix-v2"
    updated_task = task.task_at(moved_task)
    assert updated_task is not None
    listed_roots = [p.resolve() for p in updated_task.projects]
    assert other_moved.resolve() in listed_roots
    assert other_project.root.resolve() not in listed_roots

    monkeypatch.chdir(moved_task)
    clean = runner.invoke(cli, ["repair"])
    assert clean.exit_code == ExitCode.OK, clean.output
    assert "Already up to date" in clean.output


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_repair_inside_cross_depth_moved_task_with_relative_worktrees(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task repair recovers a task moved across depths on a relative-worktree repo."""
    root = tmp_path / "app"
    cloned = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert cloned.exit_code == ExitCode.OK, cloned.output
    git(root / "main", "config", "user.name", "Test User")
    folder = tmp_path / "tasks" / "fix"
    created = runner.invoke(cli, ["task", "new", str(folder), str(root)])
    assert created.exit_code == ExitCode.OK, created.output
    raw_ptr = (folder / "app" / ".git").read_text().removeprefix("gitdir:").strip()
    assert not Path(raw_ptr).is_absolute()

    nested = tmp_path / "archive" / "deep"
    nested.mkdir(parents=True)
    moved_task = folder.rename(nested / "fix")
    monkeypatch.chdir(moved_task)

    repaired = runner.invoke(cli, ["repair"])
    assert repaired.exit_code == ExitCode.OK, repaired.output
    assert "Repaired app" in repaired.output
    assert branch_of(moved_task / "app") == "u/test/fix"
    assert_link_format(
        root / "main" / ".git" / "worktrees" / "app",
        moved_task / "app",
        relative=True,
    )

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


def test_repair_reports_corrupt_task_config(
    tmp_path: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repair surfaces ConfigError when .git-wt-task.toml is malformed."""
    folder = make_task(tmp_path / "tasks" / "broken")
    (folder / task.TASK_CONFIG).write_text("not = [valid\n")
    monkeypatch.chdir(folder)
    result = runner.invoke(cli, ["repair"])
    assert result.exit_code == ExitCode.CONFIG
    assert "invalid TOML" in result.output


def test_repair_inside_moved_standalone_worktree(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repair inside a moved standalone worktree outside worktrees/ re-links it."""
    wt = make_agent_worktree(project, tmp_path)
    moved_wt = wt.rename(tmp_path / "agent-worktrees" / "wt-moved")
    monkeypatch.chdir(moved_wt)
    result = runner.invoke(cli, ["repair"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Repaired 1 worktree(s)" in result.output
    listed = git(project.main, "worktree", "list", "--porcelain")
    assert str(moved_wt.resolve()) in listed
    assert_link_format(
        project.main / ".git" / "worktrees" / "wt",
        moved_wt,
        relative=False,
    )


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_repair_inside_moved_relative_standalone_worktree(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repair inside a moved relative-link standalone worktree keeps relative links."""
    root = tmp_path / "app"
    cloned = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert cloned.exit_code == ExitCode.OK, cloned.output
    proj = Project(root)
    wt = make_agent_worktree(proj, tmp_path)
    admin_dir = proj.main / ".git" / "worktrees" / "wt"
    assert_link_format(admin_dir, wt, relative=True)

    moved_wt = wt.rename(tmp_path / "agent-worktrees" / "wt-moved")
    monkeypatch.chdir(moved_wt)
    result = runner.invoke(cli, ["repair"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Repaired 1 worktree(s)" in result.output
    listed = git(proj.main, "worktree", "list", "--porcelain")
    assert str(moved_wt.resolve()) in listed
    assert_link_format(admin_dir, moved_wt, relative=True)

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


def test_repair_updates_redirected_pr_urls_without_folder_move(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Standalone git-wt repair rewrites redirected PR URLs after a GitHub rename."""
    project.record_root()
    write_script(bin_dir / "gh", REDIRECT_GH)
    publish_pull_request(origin, 7, {"a.txt": "a\n"})
    make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    change_requests.record_checkout_url(
        project.main,
        FORK_PR_BRANCH,
        "https://github.com/o/old-r/pull/7",
    )

    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["repair"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Updated pull request URL" in result.output
    stored = git(
        project.main,
        "config",
        f"branch.{FORK_PR_BRANCH}.git-wt-pr-url",
    ).strip()
    assert stored == "https://github.com/o/new-r/pull/7"

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_repair_cross_depth_move_updates_deleted_task_worktree_relative_gitdir(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving a relative-worktree repo updates missing task gitdir so remove works."""
    root = tmp_path / "app"
    cloned = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert cloned.exit_code == ExitCode.OK, cloned.output
    git(root / "main", "config", "user.name", "Test User")
    folder = tmp_path / "tasks" / "fix"
    created = runner.invoke(cli, ["task", "new", str(folder), str(root)])
    assert created.exit_code == ExitCode.OK, created.output
    raw_gitdir = (root / "main" / ".git" / "worktrees" / "app" / "gitdir").read_text()
    assert not Path(raw_gitdir.strip()).is_absolute()
    shutil.rmtree(folder / "app")

    deep = tmp_path / "deep" / "nested"
    deep.mkdir(parents=True)
    monkeypatch.chdir(root / "main")
    renamed = runner.invoke(cli, ["rename", str(deep / "api")])
    assert renamed.exit_code == ExitCode.OK, renamed.output

    monkeypatch.chdir(deep / "api" / "main")
    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output

    monkeypatch.chdir(folder)
    removed = runner.invoke(cli, ["task", "remove"])
    assert removed.exit_code == ExitCode.OK, removed.output
    assert not folder.exists()
    branches = git(deep / "api" / "main", "branch", "--list", "u/test/fix").strip()
    assert branches == ""


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_repair_workspace_moved_together_with_relative_worktrees(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving an enclosing workspace updates .git-wt-task.toml cleanly in one pass."""
    ws = tmp_path / "ws"
    ws.mkdir()
    app = ws / "app"
    cloned = runner.invoke(cli, ["clone", str(origin), str(app)])
    assert cloned.exit_code == ExitCode.OK, cloned.output
    git(app / "main", "config", "user.name", "Test User")
    folder = ws / "tasks" / "fix"
    created = runner.invoke(cli, ["task", "new", str(folder), str(app)])
    assert created.exit_code == ExitCode.OK, created.output

    ws_new = ws.rename(tmp_path / "ws-new")
    monkeypatch.chdir(ws_new / "app" / "main")
    repaired = runner.invoke(cli, ["repair"])
    assert repaired.exit_code == ExitCode.OK, repaired.output
    cfg = task.task_at(ws_new / "tasks" / "fix")
    assert cfg is not None
    assert [p.resolve() for p in cfg.projects] == [(ws_new / "app").resolve()]

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_cross_parent_relative_move_does_not_hijack_other_team_worktree(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving team-a/app into team-b/ never hijacks team-b's live task worktree."""
    team_a = tmp_path / "team-a"
    team_b = tmp_path / "team-b"
    team_a.mkdir()
    team_b.mkdir()
    app_a = team_a / "app"
    app_b = team_b / "app"
    assert (
        runner.invoke(cli, ["clone", str(origin), str(app_a)]).exit_code == ExitCode.OK
    )
    assert (
        runner.invoke(cli, ["clone", str(origin), str(app_b)]).exit_code == ExitCode.OK
    )
    git(app_a / "main", "config", "user.name", "Test User")
    git(app_b / "main", "config", "user.name", "Test User")

    task_a = team_a / "tasks" / "fix"
    task_b = team_b / "tasks" / "fix"
    assert (
        runner.invoke(cli, ["task", "new", str(task_a), str(app_a)]).exit_code
        == ExitCode.OK
    )
    assert (
        runner.invoke(cli, ["task", "new", str(task_b), str(app_b)]).exit_code
        == ExitCode.OK
    )

    monkeypatch.chdir(app_a / "main")
    res = runner.invoke(cli, ["rename", str(team_b / "new-app")])
    assert res.exit_code == ExitCode.OK, res.output

    assert branch_of(task_a / "new-app") == "u/test/fix"
    assert (task_b / "app").is_dir()
    assert not (task_b / "new-app").exists()
    assert branch_of(task_b / "app") == "u/test/fix"
    tb_cfg = task.task_at(task_b)
    assert tb_cfg is not None
    assert [p.resolve() for p in tb_cfg.projects] == [app_b.resolve()]


def test_reused_deleted_task_path_does_not_trigger_moved_guard_or_hijack(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another live project reusing a deleted task path neither blocks nor hijacks."""
    proj_a = copy_project(templates, origin, tmp_path / "v1" / "proj")
    proj_b = copy_project(templates, origin, tmp_path / "v2" / "proj")
    folder = make_task(tmp_path / "tasks" / "fix")
    member_a = make_task_member(folder, proj_a, "u/test/fix")
    shutil.rmtree(member_a)
    make_task_member(folder, proj_b, "u/test/fix")

    monkeypatch.chdir(proj_a.main)
    listed = runner.invoke(cli, ["list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    repaired = runner.invoke(cli, ["repair"])
    assert repaired.exit_code == ExitCode.OK, repaired.output

    assert same_path(_common_dir(folder / "proj"), proj_b.main / ".git")
    cfg = task.task_at(folder)
    assert cfg is not None
    assert proj_b.root.resolve() in [p.resolve() for p in cfg.projects]


def test_moved_project_with_recreated_old_root_does_not_hijack_new_clone(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairing a moved project never hijacks a fresh clone at its old path."""
    old_path = tmp_path / "app"
    old_proj = copy_project(templates, origin, old_path)
    make_worktree(old_proj, "u/test/wip")
    moved_proj = Project(tmp_path / "app-old")
    old_proj.root.rename(moved_proj.root)
    shutil.rmtree(moved_proj.worktree_path("u/test/wip"))

    fresh_proj = copy_project(templates, origin, old_path)
    fresh_wt = make_worktree(fresh_proj, "u/test/wip")

    monkeypatch.chdir(moved_proj.main)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert same_path(_common_dir(fresh_wt), fresh_proj.main / ".git")


def test_moved_project_with_recreated_old_root_blocks_and_repairs_intact_wip(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With intact wip, recreated old_root still blocks moved_proj without hijacking."""
    old_path = tmp_path / "app"
    old_proj = copy_project(templates, origin, old_path)
    make_worktree(old_proj, "u/test/wip")
    moved_proj = Project(tmp_path / "app-old")
    old_proj.root.rename(moved_proj.root)

    fresh_proj = copy_project(templates, origin, old_path)
    fresh_wt = make_worktree(fresh_proj, "u/test/wip")
    fresh_admin_gitdir = fresh_proj.main / ".git" / "worktrees" / "wip" / "gitdir"
    fresh_gitdir_before = fresh_admin_gitdir.read_text()
    fresh_dot_git_before = (fresh_wt / ".git").read_text()

    monkeypatch.chdir(moved_proj.main)
    blocked = runner.invoke(cli, ["list"])
    assert blocked.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in blocked.output

    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    moved_wt = moved_proj.worktree_path("u/test/wip")
    assert branch_of(moved_wt) == "u/test/wip"
    assert same_path(_common_dir(moved_wt), moved_proj.main / ".git")
    assert same_path(_common_dir(fresh_wt), fresh_proj.main / ".git")
    assert fresh_admin_gitdir.read_text() == fresh_gitdir_before
    assert (fresh_wt / ".git").read_text() == fresh_dot_git_before
    moved_listed = git(moved_proj.main, "worktree", "list", "--porcelain")
    fresh_listed = git(fresh_proj.main, "worktree", "list", "--porcelain")
    assert str(moved_wt.resolve()) in moved_listed
    assert str(fresh_wt.resolve()) not in moved_listed
    assert str(fresh_wt.resolve()) in fresh_listed
    assert str(moved_wt.resolve()) not in fresh_listed

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


def test_moved_project_with_recreated_old_root_deleted_wip_and_intact_keep(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairing an intact worktree never hijacks a recreated clone at a deleted one."""
    old_path = tmp_path / "app"
    old_proj = copy_project(templates, origin, old_path)
    make_worktree(old_proj, "u/test/wip")
    make_worktree(old_proj, "u/test/keep")
    moved_proj = Project(tmp_path / "app-old")
    old_proj.root.rename(moved_proj.root)
    shutil.rmtree(moved_proj.worktree_path("u/test/wip"))

    fresh_proj = copy_project(templates, origin, old_path)
    fresh_wt = make_worktree(fresh_proj, "u/test/wip")
    fresh_admin_gitdir = fresh_proj.main / ".git" / "worktrees" / "wip" / "gitdir"
    fresh_gitdir_before = fresh_admin_gitdir.read_text()
    fresh_dot_git_before = (fresh_wt / ".git").read_text()

    monkeypatch.chdir(moved_proj.main)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    moved_keep = moved_proj.worktree_path("u/test/keep")
    assert branch_of(moved_keep) == "u/test/keep"
    assert same_path(_common_dir(moved_keep), moved_proj.main / ".git")
    assert same_path(_common_dir(fresh_wt), fresh_proj.main / ".git")
    assert fresh_admin_gitdir.read_text() == fresh_gitdir_before
    assert (fresh_wt / ".git").read_text() == fresh_dot_git_before


def test_moved_project_task_worktree_with_recreated_old_root_same_admin_name(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairing a moved project's task worktree leaves a recreated clone intact."""
    old_path = tmp_path / "app"
    old_proj = copy_project(templates, origin, old_path)
    old_task = make_task(tmp_path / "tasks" / "fix")
    make_task_member(old_task, old_proj, "u/test/fix")
    moved_proj = Project(tmp_path / "app-old")
    old_proj.root.rename(moved_proj.root)

    fresh_proj = copy_project(templates, origin, old_path)
    fresh_task = make_task(tmp_path / "tasks" / "other")
    fresh_member = make_task_member(fresh_task, fresh_proj, "u/test/other")
    fresh_admin_gitdir = fresh_proj.main / ".git" / "worktrees" / "app" / "gitdir"
    fresh_gitdir_before = fresh_admin_gitdir.read_text()
    fresh_dot_git_before = (fresh_member / ".git").read_text()

    monkeypatch.chdir(moved_proj.main)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    moved_member = old_task / "app-old"
    assert branch_of(moved_member) == "u/test/fix"
    assert same_path(_common_dir(moved_member), moved_proj.main / ".git")
    assert same_path(_common_dir(fresh_member), fresh_proj.main / ".git")
    assert fresh_admin_gitdir.read_text() == fresh_gitdir_before
    assert (fresh_member / ".git").read_text() == fresh_dot_git_before


def test_reused_deleted_task_path_survives_other_worktree_repairs(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task, standalone, and rename repairs never hijack a reused deleted task path."""
    proj_a = copy_project(templates, origin, tmp_path / "v1" / "proj")
    proj_b = copy_project(templates, origin, tmp_path / "v2" / "proj")
    old_task = make_task(tmp_path / "tasks" / "old")
    deleted_a = make_task_member(old_task, proj_a, "u/test/old")
    shutil.rmtree(deleted_a)
    live_b = make_task_member(old_task, proj_b, "u/test/old")
    live_b_dot_git_before = (live_b / ".git").read_text()

    make_worktree(proj_a, "u/test/keep")
    live_task = make_task(tmp_path / "tasks" / "live")
    make_task_member(live_task, proj_a, "u/test/live")
    moved_task = live_task.rename(tmp_path / "tasks" / "live-moved")
    standalone = make_agent_worktree(proj_a, tmp_path)
    moved_standalone = standalone.rename(tmp_path / "agent-worktrees" / "wt-moved")

    monkeypatch.chdir(moved_task)
    task_res = runner.invoke(cli, ["repair"])
    assert task_res.exit_code == ExitCode.OK, task_res.output
    assert (live_b / ".git").read_text() == live_b_dot_git_before

    monkeypatch.chdir(moved_standalone)
    standalone_res = runner.invoke(cli, ["repair"])
    assert standalone_res.exit_code == ExitCode.OK, standalone_res.output
    assert (live_b / ".git").read_text() == live_b_dot_git_before

    monkeypatch.chdir(proj_a.main)
    rename_res = runner.invoke(cli, ["rename", "proj-renamed"])
    assert rename_res.exit_code == ExitCode.OK, rename_res.output

    renamed_a = Project(tmp_path / "v1" / "proj-renamed")
    for wt in (
        renamed_a.worktree_path("u/test/keep"),
        moved_task / "proj-renamed",
        moved_standalone,
    ):
        assert same_path(_common_dir(wt), renamed_a.main / ".git")
    assert same_path(_common_dir(live_b), proj_b.main / ".git")
    assert (live_b / ".git").read_text() == live_b_dot_git_before


def test_repair_copied_standalone_worktree_warns_without_hijacking_original(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairing a copied standalone worktree warns and leaves the original intact."""
    project.record_root()
    wt = make_agent_worktree(project, tmp_path)
    copied = tmp_path / "agent-worktrees" / "wt-copy"
    shutil.copytree(wt, copied)

    monkeypatch.chdir(copied)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "worktree link points to another live checkout; skipped" in res.output
    assert "Repaired" not in res.output
    assert "Recorded project root" not in res.output
    assert "Already up to date" not in res.output
    listed = git(project.main, "worktree", "list", "--porcelain")
    assert str(wt.resolve()) in listed
    assert str(copied.resolve()) not in listed


def test_repair_copied_internal_and_task_worktrees_under_worktrees_do_not_hijack(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Copied internal, task, or foreign checkouts under worktrees/ never hijack."""
    project.record_root()
    feat = make_worktree(project, "u/test/feat")
    feat_copy = project.worktrees_dir / "u" / "test" / "feat-copy"
    shutil.copytree(feat, feat_copy)

    folder = make_task(tmp_path / "tasks" / "fix")
    task_member = make_task_member(folder, project, "u/test/fix")
    task_copy = project.worktrees_dir / "backup-proj"
    shutil.copytree(task_member, task_copy)

    other_wt = make_worktree(other_project, "u/test/feat")
    foreign_copy = project.worktrees_dir / "foreign-feat"
    shutil.copytree(other_wt, foreign_copy)

    monkeypatch.chdir(project.main)
    first = runner.invoke(cli, ["repair"])
    assert first.exit_code == ExitCode.OK, first.output
    assert "feat-copy: worktree link points to another live checkout; skipped" in (
        first.output
    )
    assert "backup-proj: worktree link points to another live checkout; skipped" in (
        first.output
    )
    assert "foreign-feat" not in first.output
    assert "Repaired" not in first.output
    assert "Already up to date" not in first.output

    listed = git(project.main, "worktree", "list", "--porcelain")
    assert str(feat.resolve()) in listed
    assert str(task_member.resolve()) in listed
    assert str(feat_copy.resolve()) not in listed
    assert str(task_copy.resolve()) not in listed
    assert str(foreign_copy.resolve()) not in listed

    second = runner.invoke(cli, ["repair"])
    assert second.exit_code == ExitCode.OK, second.output
    assert "Repaired" not in second.output


def test_repair_foreign_checkouts_under_worktrees_with_deleted_local_admins(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live or copied foreign checkouts under worktrees/ never hijack deleted admins."""
    # Deleted local internal and external admins colliding with other_project names.
    shutil.rmtree(make_worktree(project, "u/test/live-foreign"))
    shutil.rmtree(make_worktree(project, "u/test/copied-foreign"))
    old_task = make_task(tmp_path / "tasks" / "old")
    shutil.rmtree(make_task_member(old_task, project, "u/test/old"))

    live_foreign = make_worktree(
        other_project,
        "u/test/live-foreign",
        project.worktrees_dir / "live-foreign",
    )
    copied_foreign_src = make_worktree(other_project, "u/test/copied-foreign")
    copied_foreign = project.worktrees_dir / "copied-foreign"
    shutil.copytree(copied_foreign_src, copied_foreign)
    copied_ext_src = make_worktree(other_project, "u/test/proj")
    copied_ext = project.worktrees_dir / "copied-ext"
    shutil.copytree(copied_ext_src, copied_ext)

    monkeypatch.chdir(project.main)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "Repaired" not in res.output
    assert "live-foreign" not in res.output
    assert "copied-foreign" not in res.output
    assert "copied-ext" not in res.output
    assert same_path(_common_dir(live_foreign), other_project.main / ".git")
    assert same_path(_common_dir(copied_foreign), other_project.main / ".git")
    assert same_path(_common_dir(copied_ext), other_project.main / ".git")


def test_rename_with_copied_task_under_worktrees_preserves_live_task(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Renaming a project with a copied task under worktrees/ still renames the task."""
    folder = make_task(tmp_path / "tasks" / "fix")
    task_member = make_task_member(folder, project, "u/test/fix")
    shutil.copytree(task_member, project.worktrees_dir / "backup-proj")

    monkeypatch.chdir(project.main)
    res = runner.invoke(cli, ["rename", "moved"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "backup-proj: worktree link points to another live checkout; skipped" in (
        res.output
    )
    moved = Project(project.root.with_name("moved"))
    assert branch_of(folder / "moved") == "u/test/fix"
    assert same_path(_common_dir(folder / "moved"), moved.main / ".git")
    updated_task = task.task_at(folder)
    assert updated_task is not None
    assert [p.resolve() for p in updated_task.projects] == [moved.root.resolve()]


def test_repair_moved_project_with_duplicate_internal_copy_selects_original(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving a project with an internal copy selects original even with worktrees/."""
    feat = make_worktree(project, "u/worktrees/feat")
    shutil.copytree(feat, project.worktrees_dir / "u" / "worktrees" / "a-copy")
    moved = Project(tmp_path / "moved")
    project.root.rename(moved.root)

    monkeypatch.chdir(moved.main)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "Repaired 1 worktree(s)" in res.output
    assert (
        "a-copy: worktree link points to another live checkout; skipped" in res.output
    )
    moved_feat = moved.worktree_path("u/worktrees/feat")
    assert same_path(_common_dir(moved_feat), moved.main / ".git")
    listed = git(moved.main, "worktree", "list", "--porcelain")
    assert str(moved_feat.resolve()) in listed
    assert (
        str((moved.worktrees_dir / "u" / "worktrees" / "a-copy").resolve())
        not in listed
    )


def test_repair_moved_project_with_ambiguous_internal_copies_warns_both(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ambiguous internal copies without the original path both warn and are skipped."""
    feat = make_worktree(project, "u/test/feat")
    shutil.copytree(feat, project.worktrees_dir / "u" / "test" / "a-copy")
    shutil.copytree(feat, project.worktrees_dir / "u" / "test" / "b-copy")
    shutil.rmtree(feat)
    moved = Project(tmp_path / "moved")
    project.root.rename(moved.root)

    monkeypatch.chdir(moved.main)
    first = runner.invoke(cli, ["repair"])
    assert first.exit_code == ExitCode.OK, first.output
    assert "Repaired" not in first.output
    assert (
        "a-copy: worktree link points to another live checkout; skipped" in first.output
    )
    assert (
        "b-copy: worktree link points to another live checkout; skipped" in first.output
    )
    listed = git(moved.main, "worktree", "list", "--porcelain")
    assert str((moved.worktrees_dir / "u" / "test" / "a-copy").resolve()) not in listed
    assert str((moved.worktrees_dir / "u" / "test" / "b-copy").resolve()) not in listed

    second = runner.invoke(cli, ["repair"])
    assert second.exit_code == ExitCode.OK, second.output
    assert "Already up to date" not in second.output


def test_repair_rewrites_relative_links_across_depths_on_any_git_version(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pure-Python relative-link repair works across depths even on Git < 2.48."""
    project.record_root()
    live_task = make_task(tmp_path / "tasks" / "live")
    live_member = make_task_member(live_task, project, "u/test/live")
    gone_task = make_task(tmp_path / "tasks" / "gone")
    gone_member = make_task_member(gone_task, project, "u/test/gone")

    live_admin = project.main / ".git" / "worktrees" / "proj"
    gone_admin = project.main / ".git" / "worktrees" / "proj1"
    live_admin_rel = Path(
        os.path.relpath(live_member / ".git", live_admin),
    ).as_posix()
    live_ptr_rel = Path(os.path.relpath(live_admin, live_member)).as_posix()
    gone_admin_rel = Path(
        os.path.relpath(gone_member / ".git", gone_admin),
    ).as_posix()
    (live_admin / "gitdir").write_text(f"{live_admin_rel}\n")
    (live_member / ".git").write_text(f"gitdir: {live_ptr_rel}\n")
    (gone_admin / "gitdir").write_text(f"{gone_admin_rel}\n")
    shutil.rmtree(gone_member)

    deep = tmp_path / "nested" / "deep"
    deep.mkdir(parents=True)
    moved = Project(deep / "api")
    project.root.rename(moved.root)

    monkeypatch.chdir(moved.main)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "Repaired 2 worktree(s)" in res.output
    moved_live_admin = moved.main / ".git" / "worktrees" / "proj"
    moved_gone_admin = moved.main / ".git" / "worktrees" / "proj1"
    assert_link_format(moved_live_admin, live_task / "api", relative=True)
    raw_gone = (moved_gone_admin / "gitdir").read_text().strip()
    assert not Path(raw_gone).is_absolute()
    assert same_path(moved_gone_admin / raw_gone, gone_member / ".git")

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output

    # Also verify cross-depth relative task-folder repair without requiring Git 2.48+.
    nested_task = tmp_path / "archive" / "deep"
    nested_task.mkdir(parents=True)
    moved_task = live_task.rename(nested_task / "live")
    monkeypatch.chdir(moved_task)
    task_res = runner.invoke(cli, ["repair"])
    assert task_res.exit_code == ExitCode.OK, task_res.output
    assert "Repaired api" in task_res.output
    assert_link_format(moved_live_admin, moved_task / "api", relative=True)
    task_again = runner.invoke(cli, ["repair"])
    assert task_again.exit_code == ExitCode.OK, task_again.output
    assert "Already up to date" in task_again.output


def test_repair_refuses_symlink_link_files_with_warning(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repair refuses symlinked admin/gitdir and wt/.git files and warns cleanly."""
    project.record_root()
    wt_admin_sym = make_worktree(project, "u/test/admin-sym")
    admin_sym = project.main / ".git" / "worktrees" / "admin-sym"
    admin_sym_dot_git_before = (wt_admin_sym / ".git").read_text()
    victim_gitdir = tmp_path / "victim-gitdir"
    victim_gitdir.write_text((admin_sym / "gitdir").read_text())
    (admin_sym / "gitdir").unlink()
    (admin_sym / "gitdir").symlink_to(victim_gitdir)

    wt_dot_sym = make_worktree(project, "u/test/dot-sym")
    dot_sym_gitdir_before = (
        project.main / ".git" / "worktrees" / "dot-sym" / "gitdir"
    ).read_text()
    victim_dot_git = tmp_path / "victim-dot-git"
    victim_dot_git.write_text((wt_dot_sym / ".git").read_text())
    (wt_dot_sym / ".git").unlink()
    (wt_dot_sym / ".git").symlink_to(victim_dot_git)

    gone_task = make_task(tmp_path / "tasks" / "gone")
    gone_member = make_task_member(gone_task, project, "u/test/gone")
    gone_admin = project.main / ".git" / "worktrees" / "proj"
    gone_rel = Path(os.path.relpath(gone_member / ".git", gone_admin)).as_posix()
    victim_missing = tmp_path / "victim-missing"
    victim_missing.write_text(f"{gone_rel}\n")
    (gone_admin / "gitdir").unlink()
    (gone_admin / "gitdir").symlink_to(victim_missing)
    shutil.rmtree(gone_member)

    moved = Project(tmp_path / "nested" / "moved")
    moved.root.parent.mkdir()
    project.root.rename(moved.root)

    monkeypatch.chdir(moved.main)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "Repaired" not in res.output
    assert "admin-sym: worktree link" in res.output
    assert "dot-sym: worktree link" in res.output
    assert "proj: worktree link" in res.output
    assert (moved.main / ".git" / "worktrees" / "admin-sym" / "gitdir").is_symlink()
    assert (moved.worktree_path("u/test/dot-sym") / ".git").is_symlink()
    assert (moved.main / ".git" / "worktrees" / "proj" / "gitdir").is_symlink()
    assert (
        moved.worktree_path("u/test/admin-sym") / ".git"
    ).read_text() == admin_sym_dot_git_before
    assert (
        moved.main / ".git" / "worktrees" / "dot-sym" / "gitdir"
    ).read_text() == dot_sym_gitdir_before
    assert victim_gitdir.read_text() == str((wt_admin_sym / ".git").resolve()) + "\n"
    assert victim_dot_git.read_text().startswith("gitdir:")
    assert str(project.root.resolve()) in victim_dot_git.read_text()
    assert victim_missing.read_text() == f"{gone_rel}\n"

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" not in again.output


def test_regular_link_helpers_reject_fifo_socket_and_non_utf8(
    tmp_path: Path,
) -> None:
    """Link helpers refuse FIFOs and sockets and reject non-UTF-8 without truncating."""
    fifo = tmp_path / "link.fifo"
    os.mkfifo(fifo)
    with pytest.raises(repair._NonRegularLinkError):  # noqa: SLF001
        repair._read_regular_text(fifo)  # noqa: SLF001
    with pytest.raises(repair._NonRegularLinkError):  # noqa: SLF001
        repair._write_regular_text(fifo, "x\n")  # noqa: SLF001
    reader_fd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(repair._NonRegularLinkError):  # noqa: SLF001
            repair._write_regular_text(fifo, "x\n")  # noqa: SLF001
    finally:
        os.close(reader_fd)

    with tempfile.TemporaryDirectory(dir="/tmp") as sock_dir:
        sock_path = Path(sock_dir) / "s"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.bind(str(sock_path))
            with pytest.raises(repair._NonRegularLinkError):  # noqa: SLF001
                repair._read_regular_text(sock_path)  # noqa: SLF001
            with pytest.raises(repair._NonRegularLinkError):  # noqa: SLF001
                repair._write_regular_text(sock_path, "x\n")  # noqa: SLF001

    regular = tmp_path / "regular"
    regular.write_text("keep\n")
    with pytest.raises(GitWtError, match="non-UTF-8"):
        repair._write_regular_text(regular, "bad-\udcff\n")  # noqa: SLF001
    assert regular.read_text() == "keep\n"


def test_write_worktree_link_rolls_back_gitdir_on_dot_git_failure(
    project: Project,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_write_worktree_link rolls back admin/gitdir if updating wt/.git fails."""
    make_worktree(project, "u/test/feat")
    moved = Project(tmp_path / "moved")
    project.root.rename(moved.root)
    moved_admin = moved.main / ".git" / "worktrees" / "feat"
    moved_wt = moved.worktree_path("u/test/feat")
    original_gitdir = (moved_admin / "gitdir").read_text()
    moved_dot_git = moved_wt / ".git"
    real_write = repair._write_regular_text  # noqa: SLF001

    def fail_dot_git(path: Path, text: str) -> None:
        if path == moved_dot_git:
            raise PermissionError(errno.EACCES, "denied", str(path))
        real_write(path, text)

    with monkeypatch.context() as mp:
        mp.setattr(repair, "_write_regular_text", fail_dot_git)
        with pytest.raises(PermissionError):
            repair._write_worktree_link(moved_admin, moved_wt)  # noqa: SLF001
        assert (moved_admin / "gitdir").read_text() == original_gitdir

    def fail_dot_git_non_regular(path: Path, text: str) -> None:
        if path == moved_dot_git:
            raise repair._NonRegularLinkError(errno.ELOOP, "symlink", str(path))  # noqa: SLF001
        real_write(path, text)

    with monkeypatch.context() as mp:
        mp.setattr(repair, "_write_regular_text", fail_dot_git_non_regular)
        changed, warning = repair._write_worktree_link(moved_admin, moved_wt)  # noqa: SLF001
        assert changed is False
        assert warning is not None
        assert "is not a regular file; skipped" in warning
        assert (moved_admin / "gitdir").read_text() == original_gitdir

    changed, warning = repair._write_worktree_link(moved_admin, moved_wt)  # noqa: SLF001
    assert changed is True
    assert warning is None
    assert_link_format(moved_admin, moved_wt, relative=False)


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permissions")
def test_regular_link_helpers_propagate_permission_error(tmp_path: Path) -> None:
    """_read_regular_text and _write_regular_text propagate PermissionError."""
    target = tmp_path / "link"
    target.write_text("old\n")
    target.chmod(0o000)
    try:
        with pytest.raises(PermissionError):
            repair._read_regular_text(target)  # noqa: SLF001
    finally:
        target.chmod(0o444)
    try:
        with pytest.raises(PermissionError):
            repair._write_regular_text(target, "new\n")  # noqa: SLF001
    finally:
        target.chmod(0o644)
    assert target.read_text() == "old\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS case-insensitive APFS")
def test_repair_standalone_worktree_case_only_rename_on_macos(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case-only standalone worktree rename repairs cleanly on macOS."""
    project.record_root()
    wt = make_agent_worktree(project, tmp_path)
    renamed = wt.rename(tmp_path / "agent-worktrees" / "Wt")

    monkeypatch.chdir(renamed)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "Repaired 1 worktree(s)" in res.output
    assert "another live checkout" not in res.output
    gitdir_text = (project.main / ".git" / "worktrees" / "wt" / "gitdir").read_text()
    assert "/Wt/.git" in gitdir_text

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


def test_repair_task_folder_does_not_misparent_onto_wrong_project(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A moved api project is never mis-parented onto web's deleted api worktree."""
    web = copy_project(templates, origin, tmp_path / "web")
    api = copy_project(templates, origin, tmp_path / "api")
    deleted_in_web = make_worktree(web, "u/test/api")
    shutil.rmtree(deleted_in_web)

    folder = make_task(tmp_path / "tasks" / "fix")
    make_task_member(folder, web, "u/test/fix")
    make_task_member(folder, api, "u/test/fix")
    api.root.rename(tmp_path / "api-moved")

    monkeypatch.chdir(folder)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "api: project moved or missing" in res.output
    assert "Repaired api" not in res.output


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_repair_task_folder_same_depth_cross_parent_does_not_overwrite_live_peer(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Moving team-a/tasks/fix to team-b/tasks/fix re-links to team-a, not team-b."""
    team_a = tmp_path / "team-a"
    team_b = tmp_path / "team-b"
    team_a.mkdir()
    team_b.mkdir()
    app_a = team_a / "app"
    app_b = team_b / "app"
    assert (
        runner.invoke(cli, ["clone", str(origin), str(app_a)]).exit_code == ExitCode.OK
    )
    assert (
        runner.invoke(cli, ["clone", str(origin), str(app_b)]).exit_code == ExitCode.OK
    )
    git(app_a / "main", "config", "user.name", "Test User")
    git(app_b / "main", "config", "user.name", "Test User")

    task_a = team_a / "tasks" / "fix"
    task_b = team_b / "tasks" / "other"
    assert (
        runner.invoke(cli, ["task", "new", str(task_a), str(app_a)]).exit_code
        == ExitCode.OK
    )
    assert (
        runner.invoke(cli, ["task", "new", str(task_b), str(app_b)]).exit_code
        == ExitCode.OK
    )

    moved_task = task_a.rename(team_b / "tasks" / "fix")
    monkeypatch.chdir(moved_task)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "Repaired app" in res.output

    assert same_path(_common_dir(moved_task / "app"), app_a / "main" / ".git")
    assert same_path(_common_dir(task_b / "app"), app_b / "main" / ".git")


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_repair_task_folder_cross_parent_with_foreign_deleted_admin_dir(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cross-parent relative move does not attach to team-b's deleted admin entry."""
    team_a = tmp_path / "team-a"
    team_b = tmp_path / "team-b"
    team_a.mkdir()
    team_b.mkdir()
    app_a = team_a / "app"
    app_b = team_b / "app"
    assert (
        runner.invoke(cli, ["clone", str(origin), str(app_a)]).exit_code == ExitCode.OK
    )
    assert (
        runner.invoke(cli, ["clone", str(origin), str(app_b)]).exit_code == ExitCode.OK
    )
    git(app_a / "main", "config", "user.name", "Test User")
    git(app_b / "main", "config", "user.name", "Test User")

    # Give team-b/app a deleted worktree whose admin dir is also named "app".
    task_b = team_b / "tasks" / "old"
    assert (
        runner.invoke(cli, ["task", "new", str(task_b), str(app_b)]).exit_code
        == ExitCode.OK
    )
    shutil.rmtree(task_b / "app")

    task_a = team_a / "tasks" / "fix"
    assert (
        runner.invoke(cli, ["task", "new", str(task_a), str(app_a)]).exit_code
        == ExitCode.OK
    )
    moved_task = task_a.rename(team_b / "tasks" / "fix")
    monkeypatch.chdir(moved_task)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "Repaired app" in res.output
    assert same_path(_common_dir(moved_task / "app"), app_a / "main" / ".git")


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_repair_task_folder_relative_rejects_wrong_name_internal_and_ambiguous(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relative fallback rejects wrong-name, internal worktrees/, and ambiguous."""
    # (1) Wrong project name: web has deleted internal u/test/api; api moved.
    web = tmp_path / "web"
    api = tmp_path / "api"
    assert runner.invoke(cli, ["clone", str(origin), str(web)]).exit_code == ExitCode.OK
    assert runner.invoke(cli, ["clone", str(origin), str(api)]).exit_code == ExitCode.OK
    git(web / "main", "config", "user.name", "Test User")
    git(api / "main", "config", "user.name", "Test User")
    shutil.rmtree(make_worktree(Project(web), "u/test/api"))
    folder1 = tmp_path / "tasks" / "fix1"
    assert (
        runner.invoke(
            cli,
            ["task", "new", str(folder1), str(web), str(api)],
        ).exit_code
        == ExitCode.OK
    )
    raw_ptr = (folder1 / "api" / ".git").read_text().removeprefix("gitdir:").strip()
    assert not Path(raw_ptr).is_absolute()
    api.rename(tmp_path / "api-moved")
    monkeypatch.chdir(folder1)
    res1 = runner.invoke(cli, ["repair"])
    assert res1.exit_code == ExitCode.OK, res1.output
    assert "api: project moved or missing" in res1.output
    assert "Repaired api" not in res1.output

    # (2) Same-named peer listed in task with deleted internal worktrees/u/test/app.
    t_a = tmp_path / "pa" / "app"
    t_b = tmp_path / "pb" / "app"
    t_a.parent.mkdir()
    t_b.parent.mkdir()
    assert runner.invoke(cli, ["clone", str(origin), str(t_a)]).exit_code == ExitCode.OK
    assert runner.invoke(cli, ["clone", str(origin), str(t_b)]).exit_code == ExitCode.OK
    git(t_a / "main", "config", "user.name", "Test User")
    git(t_b / "main", "config", "user.name", "Test User")
    shutil.rmtree(make_worktree(Project(t_b), "u/test/app"))
    folder2 = tmp_path / "tasks" / "fix2"
    assert (
        runner.invoke(cli, ["task", "new", str(folder2), str(t_a)]).exit_code
        == ExitCode.OK
    )
    loaded2 = task.task_at(folder2)
    assert loaded2 is not None
    loaded2.record_project(Project(t_b))
    t_a.rename(tmp_path / "pa" / "app-moved")
    monkeypatch.chdir(folder2)
    res2 = runner.invoke(cli, ["repair"])
    assert res2.exit_code == ExitCode.OK, res2.output
    assert "app: project moved or missing" in res2.output
    assert "Repaired app" not in res2.output


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_repair_task_folder_relative_rejects_ambiguous_same_named_projects(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When two same-named projects in a task both lack app, repair warns instead."""
    p1 = tmp_path / "g1" / "app"
    p2 = tmp_path / "g2" / "app"
    p1.parent.mkdir()
    p2.parent.mkdir()
    assert runner.invoke(cli, ["clone", str(origin), str(p1)]).exit_code == ExitCode.OK
    assert runner.invoke(cli, ["clone", str(origin), str(p2)]).exit_code == ExitCode.OK
    git(p1 / "main", "config", "user.name", "Test User")
    git(p2 / "main", "config", "user.name", "Test User")
    other_task = tmp_path / "tasks" / "other"
    assert (
        runner.invoke(cli, ["task", "new", str(other_task), str(p2)]).exit_code
        == ExitCode.OK
    )
    shutil.rmtree(other_task / "app")

    folder = tmp_path / "tasks" / "fix"
    assert (
        runner.invoke(cli, ["task", "new", str(folder), str(p1)]).exit_code
        == ExitCode.OK
    )
    loaded = task.task_at(folder)
    assert loaded is not None
    loaded.record_project(Project(p2))

    deep = tmp_path / "archive" / "deep"
    deep.mkdir(parents=True)
    moved_task = folder.rename(deep / "fix")
    monkeypatch.chdir(moved_task)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "app: project moved or missing" in res.output
    assert "Repaired app" not in res.output


def test_repair_copied_task_folder_warns_without_hijacking_live_checkout(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repairing a copied task folder warns and leaves the original checkout intact."""
    folder = make_task(tmp_path / "tasks" / "fix")
    make_task_member(folder, project, "u/test/fix")
    copied = tmp_path / "tasks" / "fix-copy"
    shutil.copytree(folder, copied)

    monkeypatch.chdir(copied)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "worktree link points to another live checkout; skipped" in res.output
    assert "Already up to date" not in res.output
    listed = git(project.main, "worktree", "list", "--porcelain")
    assert str((folder / "proj").resolve()) in listed
    assert str((copied / "proj").resolve()) not in listed


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS case-insensitive APFS")
def test_repair_task_folder_case_only_rename_on_macos(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case-only task folder rename repairs cleanly on macOS without false warning."""
    folder = make_task(tmp_path / "tasks" / "fix")
    make_task_member(folder, project, "u/test/fix")
    renamed = folder.rename(tmp_path / "tasks" / "Fix")

    monkeypatch.chdir(renamed)
    res = runner.invoke(cli, ["repair"])
    assert res.exit_code == ExitCode.OK, res.output
    assert "another live checkout" not in res.output
    assert "Repaired proj" in res.output

    listed = runner.invoke(cli, ["task", "list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    assert "proj" in listed.stdout
    assert "no git-wt managed project" not in listed.output

    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS case-insensitive APFS")
def test_macos_case_mismatched_foreign_task_and_lock_dedup(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Case-mismatched reused task path on macOS does not hijack, and locks dedup."""
    proj_a = copy_project(templates, origin, tmp_path / "v1" / "proj")
    proj_b = copy_project(templates, origin, tmp_path / "v2" / "proj")
    folder = make_task(tmp_path / "tasks" / "fix")
    member_a = make_task_member(folder, proj_a, "u/test/fix")
    shutil.rmtree(member_a)
    renamed_folder = folder.rename(tmp_path / "tasks" / "Fix")
    make_task_member(renamed_folder, proj_b, "u/test/fix")

    # Add a second admin entry in proj_a pointing at tasks/Fix so two case variants
    # point to the same on-disk task folder; repair must not self-deadlock.
    make_worktree(proj_a, "u/test/alt", renamed_folder / "alt")

    monkeypatch.chdir(proj_a.main)
    listed = runner.invoke(cli, ["list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    repaired = runner.invoke(cli, ["repair"])
    assert repaired.exit_code == ExitCode.OK, repaired.output
    assert same_path(_common_dir(renamed_folder / "proj"), proj_b.main / ".git")


def test_repair_retries_lock_acquisition_when_new_task_appears(
    project: Project,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """repair_project retries task locks if a new task attaches before project lock."""
    t1 = make_task(tmp_path / "tasks" / "t1")
    t2 = make_task(tmp_path / "tasks" / "t2")
    make_task_member(t1, project, "u/test/t1")
    locked_history: list[Path] = []
    injected = False
    real_task_lock = locking.task_lock

    @contextlib.contextmanager
    def spy_task_lock(folder: Path) -> Generator[None]:
        nonlocal injected
        locked_history.append(folder)
        if not injected:
            injected = True
            make_task_member(t2, project, "u/test/t2")
        with real_task_lock(folder):
            yield

    monkeypatch.setattr(repair, "task_lock", spy_task_lock)
    repair.repair_project(project)
    assert any(same_path(p, t2) for p in locked_history)


def test_gh_repository_and_resolve_repository_redirect(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """gh.repository and resolve_repository_redirect handle valid and error outputs."""
    log = tmp_path / "gh-log"
    script = f"""\
printf '%s\\n' "$*" >> "{log}"
case "${{FAKE_MODE:-ok}}" in
    ok)
        case "$1 $2" in
            "repo view")
                echo '{{"nameWithOwner":"Org/New","url":"https://ghe.local/Org/New"}}'
                ;;
            "api graphql")
                printf '{{"data":{{"repository":'
                printf '{{"nameWithOwner":"Org/New",'
                printf '"url":"https://ghe.local/Org/New"}}}}}}\\n'
                ;;
        esac
        ;;
    not_found)
        printf '{{"data":{{"repository":null}},'
        printf '"errors":[{{"type":"NOT_FOUND","message":"missing"}}]}}\\n'
        exit 1
        ;;
    forbidden)
        printf '{{"data":{{"repository":null}},'
        printf '"errors":[{{"type":"FORBIDDEN","message":"denied"}}]}}\\n'
        exit 1
        ;;
    malformed_zero)
        echo "<html>proxy error</html>"
        exit 0
        ;;
    errors_zero)
        printf '{{"data":{{"repository":null}},'
        printf '"errors":[{{"type":"FORBIDDEN","message":"denied"}}]}}\\n'
        exit 0
        ;;
    not_found_zero)
        printf '{{"data":{{"repository":null}},'
        printf '"errors":[{{"type":"NOT_FOUND","message":"missing"}}]}}\\n'
        exit 0
        ;;
    missing_repo_key_zero)
        echo '{{"data":{{}}}}'
        exit 0
        ;;
esac
"""
    write_script(bin_dir / "gh", script)
    provider = github.GitHubProvider()
    repo = provider.repository(tmp_path)
    assert repo.identity == ("ghe.local", "org/new")

    resolved = provider.resolve_repository_redirect(tmp_path, "ghe.local", "org/old")
    assert resolved is not None
    assert resolved.identity == ("ghe.local", "org/new")
    logged = log.read_text()
    assert "--hostname ghe.local" in logged
    assert "-f owner=org" in logged
    assert "-f name=old" in logged
    assert github.QUERY_REPO_REDIRECT in logged

    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("FAKE_MODE", "not_found")
        assert (
            provider.resolve_repository_redirect(tmp_path, "ghe.local", "org/old")
            is None
        )

        mp.setenv("FAKE_MODE", "not_found_zero")
        assert (
            provider.resolve_repository_redirect(tmp_path, "ghe.local", "org/old")
            is None
        )

        mp.setenv("FAKE_MODE", "forbidden")
        with pytest.raises(GitWtError):
            provider.resolve_repository_redirect(tmp_path, "ghe.local", "org/old")

        mp.setenv("FAKE_MODE", "malformed_zero")
        with pytest.raises(GitWtError, match="unexpected output"):
            provider.resolve_repository_redirect(tmp_path, "ghe.local", "org/old")

        mp.setenv("FAKE_MODE", "missing_repo_key_zero")
        with pytest.raises(GitWtError, match="unexpected output"):
            provider.resolve_repository_redirect(tmp_path, "ghe.local", "org/old")

        mp.setenv("FAKE_MODE", "errors_zero")
        with pytest.raises(GitWtError):
            provider.resolve_repository_redirect(tmp_path, "ghe.local", "org/old")
