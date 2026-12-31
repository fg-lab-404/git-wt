# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt switch``."""

import shutil
from pathlib import Path
from typing import NoReturn

import pytest
from click.testing import CliRunner

from git_wt import console
from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.project import NOT_A_PROJECT, Project
from tests.conftest import make_task, make_task_member, make_worktree, same_path

pytestmark = pytest.mark.usefixtures("in_main")


@pytest.mark.parametrize("name", ["feat", "u/test/feat"])
def test_switch_requests_cd(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
    name: str,
) -> None:
    """With the shell integration, switch asks the shell to cd and prints nothing."""
    path = make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["switch", name])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), path)
    assert result.output == ""


@pytest.mark.parametrize("name", ["fix-login", "u/test/fix-login"])
def test_switch_to_a_task_worktree_requests_its_task_folder(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    cd_file: Path,
    name: str,
) -> None:
    """A task worktree's name moves the shell into its task folder."""
    folder = make_task(tmp_path / "fix-login")
    make_task_member(folder, project, "u/test/fix-login")
    result = runner.invoke(cli, ["switch", name])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), folder)


def test_switch_through_a_symlink_in_worktrees(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    cd_file: Path,
) -> None:
    """A worktree whose folder under worktrees/ leads through a symlink is found."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (project.worktrees_dir / "release").symlink_to(elsewhere)
    path = make_worktree(project, "release/2.4.0")
    result = runner.invoke(cli, ["switch", "release/2.4.0"])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), path)


def test_switch_treats_a_worktree_under_worktrees_as_the_layouts(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
) -> None:
    """A task config beside a worktree under worktrees/ doesn't send the shell there."""
    path = make_worktree(project, "u/test/feat")
    make_task(path.parent)
    result = runner.invoke(cli, ["switch", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), path)


def test_switch_by_full_name_reads_no_git_config(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A full name found under worktrees/ reads no git config."""
    path = make_worktree(project, "release/2.4.0")

    def no_config(_cwd: Path, _pattern: str) -> NoReturn:
        """Fail the command if git config is read."""
        raise AssertionError

    monkeypatch.setattr("git_wt.external_clis.git.config_key_value_pairs", no_config)
    result = runner.invoke(cli, ["switch", "release/2.4.0"])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), path)


def test_switch_prints_cd_hint(project: Project, runner: CliRunner) -> None:
    """Without the shell integration, the cd to run is printed."""
    path = make_worktree(project, "release/2.4.0")
    result = runner.invoke(cli, ["switch", "release/2.4.0"])
    assert result.exit_code == ExitCode.OK, result.output
    assert f"cd {console.shell_path(path)}" in result.stdout


def test_switch_unknown_name(runner: CliRunner, cd_file: Path) -> None:
    """A name with no worktree fails and leaves the shell where it is."""
    result = runner.invoke(cli, ["switch", "nope"])
    assert result.exit_code == ExitCode.FAILURE
    assert "no worktree for branch 'u/test/nope'" in result.output
    assert cd_file.read_text() == ""


@pytest.mark.parametrize(
    ("name", "hint"),
    [("feat", "git-wt remove feat"), ("feat x", "git-wt remove 'feat x'")],
)
def test_switch_to_a_deleted_directory(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
    name: str,
    hint: str,
) -> None:
    """A worktree whose directory is gone fails with the remove command to run."""
    shutil.rmtree(make_worktree(project, "u/test/feat"))
    shutil.rmtree(make_worktree(project, "u/test/feat-x"))
    result = runner.invoke(cli, ["switch", name])
    assert result.exit_code == ExitCode.FAILURE
    assert hint in result.output
    assert cd_file.read_text() == ""


def test_switch_outside_project(
    tmp_path: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside a project the clone hint is printed."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli, ["switch", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert NOT_A_PROJECT in result.output


@pytest.mark.usefixtures("providers_missing")
@pytest.mark.parametrize(
    ("name", "index"),
    [
        ("7", 0),
        ("pr-7", 0),
        ("https://github.com/O/R/pull/7/files", 0),
        ("ALICE:feature", 0),
        ("gh/bob/8/head", 1),
    ],
)
def test_switch_finds_a_pull_request(
    runner: CliRunner,
    cd_file: Path,
    pr_worktrees: tuple[Path, Path],
    name: str,
    index: int,
) -> None:
    """Each kind of pull request reference reaches its worktree, without gh.

    The head branch of a pull request from the repository itself finds it too.
    """
    result = runner.invoke(cli, ["switch", name])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), pr_worktrees[index])


def test_a_number_means_the_pull_request(
    project: Project,
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
) -> None:
    """A topic named like a number is reached by its full name."""
    topic = make_worktree(project, "u/test/7")
    result = runner.invoke(cli, ["switch", "7"])
    assert f"cd {console.shell_path(pr_worktrees[0])}" in result.stdout
    result = runner.invoke(cli, ["switch", "u/test/7"])
    assert f"cd {console.shell_path(topic)}" in result.stdout


@pytest.mark.parametrize(
    ("name", "error"),
    [
        (
            "99",
            (
                "no worktree for pull request #99; "
                "check it out with: git-wt add --remote 99"
            ),
        ),
        ("#99", "check it out with: git-wt add --remote '#99'"),
        (
            "bob:x",
            "no worktree for bob:x; check it out with: git-wt add --remote bob:x",
        ),
    ],
)
def test_switch_to_a_pull_request_without_a_worktree(
    runner: CliRunner,
    cd_file: Path,
    name: str,
    error: str,
) -> None:
    """A pull request with no worktree shows the add that makes one."""
    result = runner.invoke(cli, ["switch", name])
    assert result.exit_code == ExitCode.FAILURE
    assert error in result.output
    assert cd_file.read_text() == ""


def test_switch_to_bare_top_level_branch_emits_no_normalization_note(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
) -> None:
    """Resolving a bare top-level branch does not print a normalization note."""
    path = make_worktree(project, "Release_1")
    result = runner.invoke(cli, ["switch", "Release_1"])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), path)
    assert "name normalized" not in result.output
