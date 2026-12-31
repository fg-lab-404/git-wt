# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt home``."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt import console
from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.project import NOT_A_PROJECT, Project
from tests.conftest import same_path

pytestmark = pytest.mark.usefixtures("in_main")


def test_home_requests_cd(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    cd_file: Path,
) -> None:
    """With the shell integration, home asks the shell to cd and prints nothing."""
    monkeypatch.chdir(project.root)
    result = runner.invoke(cli, ["home"])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), project.main)
    assert result.output == ""


def test_home_prints_cd_hint(project: Project, runner: CliRunner) -> None:
    """Without the shell integration, the cd to run is printed."""
    result = runner.invoke(cli, ["home"])
    assert result.exit_code == ExitCode.OK, result.output
    assert f"cd {console.shell_path(project.main)}" in result.output


def test_home_outside_project(
    tmp_path: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside a project the clone hint is printed."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli, ["home"])
    assert result.exit_code == ExitCode.FAILURE
    assert NOT_A_PROJECT in result.output
