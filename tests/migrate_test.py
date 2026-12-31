# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt self migrate``."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.project import Project
from tests.conftest import (
    commit_files,
    git,
    make_config,
    write_config,
    write_files,
)

pytestmark = pytest.mark.usefixtures("in_main")

OLD_CONFIG = make_config(template="old/{topic}")


@pytest.fixture
def old_layout(project: Project) -> Project:
    """Return a project whose only config is an uncommitted main/tooling/git-wt.toml."""
    project.local_config_path.unlink()
    write_files(project.main, {"tooling/git-wt.toml": OLD_CONFIG})
    return project


def test_migrate_moves_uncommitted_config_to_root(
    old_layout: Project,
    runner: CliRunner,
) -> None:
    """The config moves to the root, its empty tooling/ goes, and a rerun is a no-op."""
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Moved" in result.output
    assert old_layout.local_config_path.read_text() == OLD_CONFIG
    assert not (old_layout.main / "tooling").exists()
    again = runner.invoke(cli, ["self", "migrate"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


def test_migrate_keeps_other_tooling_files(
    old_layout: Project,
    runner: CliRunner,
) -> None:
    """tooling/ stays when it holds other files."""
    write_files(old_layout.main, {"tooling/other.sh": "echo\n"})
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (old_layout.main / "tooling" / "other.sh").is_file()
    assert not old_layout.shared_config_path.exists()


def test_migrate_copies_a_symlinked_config_into_a_regular_file(
    old_layout: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A symlinked config lands at the root as a regular file with its contents."""
    target = tmp_path / "dotfiles.toml"
    old_layout.shared_config_path.rename(target)
    old_layout.shared_config_path.symlink_to(target)
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.OK, result.output
    local = old_layout.local_config_path
    assert not local.is_symlink()
    assert local.read_text() == OLD_CONFIG
    assert not old_layout.shared_config_path.exists(follow_symlinks=False)
    assert old_layout.config_path() == local


def test_migrate_keeps_tooling_while_it_is_the_working_directory(
    old_layout: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run from main/tooling, migrate moves the config and leaves the directory."""
    tooling = old_layout.shared_config_path.parent
    monkeypatch.chdir(tooling)
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.OK, result.output
    assert tooling.is_dir()
    assert old_layout.local_config_path.read_text() == OLD_CONFIG


def test_migrate_moves_a_config_that_does_not_parse(
    old_layout: Project,
    runner: CliRunner,
) -> None:
    """The config is moved without being loaded."""
    old_layout.shared_config_path.write_text("not = [toml\n")
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.OK, result.output
    assert old_layout.local_config_path.read_text() == "not = [toml\n"


def test_migrate_drops_a_copy_identical_to_the_root_config(
    old_layout: Project,
    runner: CliRunner,
) -> None:
    """An uncommitted copy of the root config is deleted."""
    write_config(old_layout, OLD_CONFIG)
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "has the same settings" in result.output
    assert not old_layout.shared_config_path.exists()
    assert old_layout.local_config_path.read_text() == OLD_CONFIG


def test_migrate_refuses_when_the_two_configs_differ(
    old_layout: Project,
    runner: CliRunner,
) -> None:
    """Two different configs are left alone with a config error."""
    root_config = make_config(template="new/{topic}")
    write_config(old_layout, root_config)
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.CONFIG
    assert "differ" in result.output
    assert old_layout.shared_config_path.read_text() == OLD_CONFIG
    assert old_layout.local_config_path.read_text() == root_config


def test_migrate_leaves_a_committed_config(project: Project, runner: CliRunner) -> None:
    """A committed main/tooling/git-wt.toml needs no migration."""
    commit_files(project.main, {"tooling/git-wt.toml": OLD_CONFIG})
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Already up to date" in result.output
    assert project.shared_config_path.read_text() == OLD_CONFIG
    assert project.local_config_path.is_file()


def test_migrate_leaves_a_config_committed_in_a_submodule(
    tmp_path: Path,
    project: Project,
    runner: CliRunner,
) -> None:
    """A tooling/ submodule that commits git-wt.toml needs no migration."""
    tooling = tmp_path / "tooling-repo"
    tooling.mkdir()
    git(tooling, "init", "-q", "-b", "main")
    commit_files(tooling, {"git-wt.toml": OLD_CONFIG})
    git(
        project.main,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(tooling),
        "tooling",
    )
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Already up to date" in result.output
    assert project.shared_config_path.read_text() == OLD_CONFIG


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_migrate_refuses_a_root_config_that_is_not_a_regular_file(
    old_layout: Project,
    runner: CliRunner,
    kind: str,
) -> None:
    """A symlink or directory at <root>/git-wt.toml stops migrate; nothing moves."""
    local = old_layout.local_config_path
    if kind == "symlink":
        local.symlink_to(old_layout.shared_config_path)
    else:
        local.mkdir()
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.CONFIG
    assert "must be a regular file" in result.output
    assert old_layout.shared_config_path.read_text() == OLD_CONFIG
    assert local.is_symlink() == (kind == "symlink")


def test_migrate_refuses_a_config_stored_outside_main(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A tooling/ symlinked out of main/ stops migrate; the outside file stays."""
    project.local_config_path.unlink()
    outside = tmp_path / "dotfiles"
    write_files(outside, {"git-wt.toml": OLD_CONFIG})
    (project.main / "tooling").symlink_to(outside)
    result = runner.invoke(cli, ["self", "migrate"])
    assert result.exit_code == ExitCode.CONFIG
    assert "is stored outside main/" in result.output
    assert (outside / "git-wt.toml").read_text() == OLD_CONFIG
    assert not project.local_config_path.exists(follow_symlinks=False)
