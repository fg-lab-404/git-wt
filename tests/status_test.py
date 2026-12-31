# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt status``."""

from importlib.metadata import version
from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt import console
from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.project import Project
from tests.conftest import (
    commit_files,
    enable,
    git,
    make_config,
    make_worktree,
    write_files,
)

pytestmark = pytest.mark.usefixtures("in_main")


def test_status_outside_project(
    tmp_path: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside a project the bare hint is printed and the exit code is 1."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == ExitCode.FAILURE
    assert (
        result.output.strip()
        == "Not a git-wt managed project (run: git-wt clone <url> <path>)"
    )


def test_status_no_agents(project: Project, runner: CliRunner) -> None:
    """Without .claude/ the agents line says none were detected."""
    make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == ExitCode.OK, result.output
    assert result.output.splitlines() == [
        f"Project: {project.root.resolve()}",
        "Worktrees: 1",
        "",
        "Code agents: none detected",
    ]


@pytest.mark.usefixtures("settings")
def test_status_agent_table(runner: CliRunner) -> None:
    """The agent table shows worktree support and state before and after enable."""
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (
        "  claude-code  worktree support: full  "
        "✗ disabled (run: git-wt code-agent enable claude-code)"
    ) in result.output
    enable(runner)
    result = runner.invoke(cli, ["status"])
    assert "  claude-code  worktree support: full  ✓ enabled" in result.output


@pytest.mark.parametrize(
    ("ref_args", "warning"),
    [
        (
            ["--delete", "refs/remotes/origin/HEAD"],
            "origin/HEAD is not set (run: git remote set-head origin --auto)",
        ),
        (
            ["refs/remotes/origin/HEAD", "refs/remotes/origin/gone"],
            "origin/HEAD points at refs/remotes/origin/gone",
        ),
    ],
)
def test_status_warns_about_origin_head(
    project: Project,
    runner: CliRunner,
    ref_args: list[str],
    warning: str,
) -> None:
    """A missing or dangling origin/HEAD is called out."""
    git(project.main, "symbolic-ref", *ref_args)
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == ExitCode.OK, result.output
    assert warning in result.output


def test_status_verbose(project: Project, runner: CliRunner) -> None:
    """--verbose adds config, versions, and the worktree list."""
    path = make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["status", "--verbose"])
    assert result.exit_code == ExitCode.OK, result.output
    assert f"Config: {project.local_config_path.resolve()}" in result.output
    assert "  naming.template = u/{git_user_first_name}/{topic}" in result.output
    assert "  hooks.post_create = []" in result.output
    assert "  provider.type = auto" in result.output
    assert f"git-wt {version('git-wt')}; git version" in result.output
    assert f"  {path.resolve()}  u/test/feat" in result.output


def test_status_verbose_without_config(project: Project, runner: CliRunner) -> None:
    """With no config file, --verbose says the defaults are in use."""
    project.local_config_path.unlink()
    result = runner.invoke(cli, ["status", "--verbose"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Config: none (built-in defaults)" in result.output
    assert "  naming.template = u/{git_user_first_name}/{topic}" in result.output


def test_status_warns_about_uncommitted_shared_config(
    project: Project,
    runner: CliRunner,
) -> None:
    """An uncommitted main/tooling/git-wt.toml points at git-wt self migrate."""
    write_files(project.main, {"tooling/git-wt.toml": make_config()})
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (
        "tooling/git-wt.toml is not committed, and git clean deletes it "
        "(commit it, or run: git-wt self migrate)"
    ) in result.output
    assert "is ignored" not in result.output


def test_status_counts_a_config_git_cannot_list_as_uncommitted(
    project: Project,
    runner: CliRunner,
) -> None:
    """A tooling/ that git cannot read leaves its config uncommitted, not an error."""
    write_files(
        project.main,
        {
            "tooling/git-wt.toml": make_config(),
            "tooling/.git": "gitdir: /nonexistent\n",
        },
    )
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "tooling/git-wt.toml is not committed" in result.output


def test_status_warns_about_overridden_root_config(
    project: Project,
    runner: CliRunner,
) -> None:
    """A root config shadowed by a committed one is called out with the rm to run."""
    commit_files(project.main, {"tooling/git-wt.toml": make_config()})
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "git-wt.toml is ignored while" in result.output
    rm_line = f"then run: rm {console.shell_path(project.local_config_path.resolve())})"
    assert rm_line in result.output
    assert "git-wt self migrate" not in result.output


def test_status_quiet_with_only_a_committed_config(
    project: Project,
    runner: CliRunner,
) -> None:
    """A committed config alone needs no fix."""
    commit_files(project.main, {"tooling/git-wt.toml": make_config()})
    project.local_config_path.unlink()
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "git-wt.toml" not in result.output


def test_status_reports_unreadable_settings(
    runner: CliRunner,
    settings: Path,
) -> None:
    """A settings file git-wt cannot use is shown per agent; the rest still prints."""
    settings.write_text('{"hooks": []}')
    result = runner.invoke(cli, ["status", "--verbose"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "unreadable" in result.output
    assert "Config:" in result.output


def test_status_warns_when_project_folder_moved(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A moved project prints a warning pointing at git-wt repair without failing."""
    project.record_root()
    moved = tmp_path / "renamed"
    project.root.rename(moved)
    monkeypatch.chdir(moved / "main")
    result = runner.invoke(cli, ["status"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "project folder moved" in result.output
    assert "git-wt repair" in result.output
