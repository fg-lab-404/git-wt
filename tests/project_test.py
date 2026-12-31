# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for project root detection."""

from pathlib import Path

import pytest

from git_wt.errors import ConfigError, NotAProjectError
from git_wt.project import Project, find_project
from tests.conftest import git, make_agent_worktree, write_config, write_files


def make_layout(root: Path) -> None:
    """Create both layout markers under ``root``: main/.git and worktrees/."""
    (root / "main" / ".git").mkdir(parents=True)
    (root / "worktrees").mkdir()


@pytest.mark.parametrize(
    "start",
    ["", "main", "main/src/deep", "worktrees", "worktrees/u/test/x/src"],
)
def test_find_project_walks_up(tmp_path: Path, start: str) -> None:
    """Detection works from the root, main/, and inside worktrees."""
    make_layout(tmp_path)
    (tmp_path / start).mkdir(parents=True, exist_ok=True)
    assert find_project(tmp_path / start).root == tmp_path.resolve()


def test_find_project_uses_cwd_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without an argument the walk starts at the working directory."""
    make_layout(tmp_path)
    monkeypatch.chdir(tmp_path / "main")
    assert find_project().root == tmp_path.resolve()


def test_find_project_requires_both_markers(tmp_path: Path) -> None:
    """A main/ checkout without worktrees/ (or the reverse) is not a project."""
    (tmp_path / "main" / ".git").mkdir(parents=True)
    with pytest.raises(NotAProjectError, match="Not a git-wt managed project"):
        find_project(tmp_path / "main")


def test_find_project_not_found(tmp_path: Path) -> None:
    """A plain directory reports the clone hint."""
    with pytest.raises(NotAProjectError, match=r"git-wt clone <url> <path>"):
        find_project(tmp_path)


def test_find_project_from_worktree_outside_layout(
    project: Project,
    tmp_path: Path,
) -> None:
    """A worktree an agent put elsewhere leads back to its project through git."""
    elsewhere = make_agent_worktree(project, tmp_path)
    (elsewhere / "sub").mkdir()
    assert find_project(elsewhere / "sub").root == project.root.resolve()


def test_find_project_ignores_other_repositories(tmp_path: Path) -> None:
    """A repository named main/ without the layout around it is not a project."""
    repo = tmp_path / "main"
    repo.mkdir()
    git(repo, "init", "-q")
    with pytest.raises(NotAProjectError):
        find_project(repo)


def test_find_project_missing_path(tmp_path: Path) -> None:
    """A path that does not exist, outside any project, is not a project."""
    with pytest.raises(NotAProjectError):
        find_project(tmp_path / "gone")


def test_layout_paths(tmp_path: Path) -> None:
    """Every layout path hangs off the root."""
    project = Project(tmp_path)
    assert project.main == tmp_path / "main"
    assert project.worktrees_dir == tmp_path / "worktrees"
    assert project.shared_config_path == tmp_path / "main" / "tooling" / "git-wt.toml"
    assert project.local_config_path == tmp_path / "git-wt.toml"
    assert (
        project.worktree_path("u/test/x") == tmp_path / "worktrees" / "u" / "test" / "x"
    )


def test_config_path_prefers_shared_then_local(tmp_path: Path) -> None:
    """The committed config wins over the root one; with neither there is none."""
    project = Project(tmp_path)
    assert project.config_path() is None
    write_config(project, "")
    assert project.config_path() == project.local_config_path
    write_files(project.main, {"tooling/git-wt.toml": ""})
    assert project.config_path() == project.shared_config_path


def test_find_project_from_a_deleted_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A working directory that no longer exists gets a clear error."""
    gone = tmp_path / "gone"
    gone.mkdir()
    monkeypatch.chdir(gone)
    gone.rmdir()
    with pytest.raises(NotAProjectError, match="no longer exists"):
        find_project()


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_config_path_rejects_a_local_config_that_is_not_a_regular_file(
    tmp_path: Path,
    kind: str,
) -> None:
    """A symlink or directory at <root>/git-wt.toml is a config error."""
    project = Project(tmp_path)
    if kind == "symlink":
        target = tmp_path / "elsewhere.toml"
        target.write_text("")
        project.local_config_path.symlink_to(target)
    else:
        project.local_config_path.mkdir()
    with pytest.raises(ConfigError, match="must be a regular file"):
        project.config_path()


def test_config_path_prefers_shared_over_a_symlinked_local_config(
    tmp_path: Path,
) -> None:
    """A symlinked root config does not matter while the shared config exists."""
    project = Project(tmp_path)
    write_files(project.main, {"tooling/git-wt.toml": ""})
    project.local_config_path.symlink_to(project.shared_config_path)
    assert project.config_path() == project.shared_config_path


@pytest.mark.parametrize("kind", ["dangling symlink", "directory"])
def test_config_path_rejects_a_broken_shared_config(tmp_path: Path, kind: str) -> None:
    """A dangling symlink or directory at main/tooling/git-wt.toml is a config error."""
    project = Project(tmp_path)
    write_config(project, "")
    shared = project.shared_config_path
    shared.parent.mkdir(parents=True)
    if kind == "dangling symlink":
        shared.symlink_to(tmp_path / "gone.toml")
    else:
        shared.mkdir()
    with pytest.raises(ConfigError, match="must be a file or a symlink to a file"):
        project.config_path()


def test_config_path_accepts_a_shared_config_symlinked_to_a_file(
    tmp_path: Path,
) -> None:
    """main/tooling/git-wt.toml may link to a file elsewhere."""
    project = Project(tmp_path)
    target = tmp_path / "team.toml"
    target.write_text("")
    project.shared_config_path.parent.mkdir(parents=True)
    project.shared_config_path.symlink_to(target)
    assert project.config_path() == project.shared_config_path
