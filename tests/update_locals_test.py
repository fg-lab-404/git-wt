# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt update-locals``."""

import shutil
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.project import Project
from tests.conftest import (
    make_config,
    make_task,
    make_task_member,
    make_worktree,
    write_config,
)

pytestmark = pytest.mark.usefixtures("in_main")


@pytest.fixture(autouse=True)
def _manifest(project: Project) -> None:
    """Give the project a one-file manifest; main/.env holds ``A=1``."""
    write_config(project, make_config(copy=[".env"]))
    (project.main / ".env").write_text("A=1\n")


def test_no_worktrees(runner: CliRunner) -> None:
    """With nothing to sync into, the add hint is printed."""
    result = runner.invoke(cli, ["update-locals"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "No worktrees." in result.output


def test_new_files_are_added_without_prompt(
    project: Project,
    runner: CliRunner,
) -> None:
    """Files missing from a worktree are added and no confirmation is needed."""
    one = make_worktree(project, "u/test/one")
    two = make_worktree(project, "u/test/two")
    result = runner.invoke(cli, ["update-locals"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "→ .env  (new)" in result.output
    assert "Proceed?" not in result.output
    assert "2 worktree(s), 2 change(s)." in result.output
    assert "Synced 2 worktree(s)" in result.output
    assert (one / ".env").read_text() == "A=1\n"
    assert (two / ".env").read_text() == "A=1\n"


def test_task_worktrees_are_synced(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A task folder's worktree gets the manifest files too."""
    folder = make_task(tmp_path / "fix-login")
    member = make_task_member(folder, project, "u/test/fix-login")
    result = runner.invoke(cli, ["update-locals"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (member / ".env").read_text() == "A=1\n"


def test_identical_files_are_skipped(project: Project, runner: CliRunner) -> None:
    """A worktree whose copy matches main/ shows no changes."""
    one = make_worktree(project, "u/test/one")
    shutil.copy(project.main / ".env", one / ".env")
    result = runner.invoke(cli, ["update-locals"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "u/test/one:\n  (no changes)" in result.output
    assert "1 worktree(s), 0 change(s)." in result.output
    assert "Synced" not in result.output


def test_overwrite_prompts(project: Project, runner: CliRunner) -> None:
    """A differing copy prompts; declining keeps it, accepting replaces it."""
    target = make_worktree(project, "u/test/one") / ".env"
    target.write_text("A=edited\n")
    result = runner.invoke(cli, ["update-locals"], input="n\n")
    assert result.exit_code == ExitCode.OK, result.output
    assert (
        "⚠ .env  (worktree's copy differs from main/, will be replaced)"
        in result.output
    )
    assert "Cancelled." in result.output
    assert target.read_text() == "A=edited\n"
    result = runner.invoke(cli, ["update-locals"], input="y\n")
    assert result.exit_code == ExitCode.OK, result.output
    assert target.read_text() == "A=1\n"


def test_dry_run_writes_nothing(project: Project, runner: CliRunner) -> None:
    """--dry-run prints the plan only."""
    one = make_worktree(project, "u/test/one")
    result = runner.invoke(cli, ["update-locals", "--dry-run"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "→ .env  (new)" in result.output
    assert not (one / ".env").exists()


def test_post_update_locals_runs_in_changed_worktrees(
    project: Project,
    runner: CliRunner,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """The hook runs only where files were written, with its output on stderr."""
    unchanged = make_worktree(project, "u/test/unchanged")
    shutil.copy(project.main / ".env", unchanged / ".env")
    make_worktree(project, "u/test/changed")
    hooks = ['printf "synced %s\\n" "$GIT_WT_BRANCH"', "false"]
    write_config(project, make_config(copy=[".env"], post_update_locals=hooks))
    result = runner.invoke(cli, ["update-locals"])
    assert result.exit_code == ExitCode.OK, result.output
    hook_output = capfd.readouterr().err
    assert "synced u/test/changed" in hook_output
    assert "synced u/test/unchanged" not in hook_output
    assert "post_update_locals hook [2/2] exited 1" in result.output
    assert "the files were written" in result.output


def test_missing_worktree_directory_is_skipped(
    project: Project,
    runner: CliRunner,
) -> None:
    """A registered worktree whose directory was deleted is not recreated."""
    path = make_worktree(project, "u/test/gone")
    shutil.rmtree(path)
    result = runner.invoke(cli, ["update-locals"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not path.exists()


@pytest.mark.usefixtures("prompt_checks_lock")
def test_update_locals_prompts_without_the_lock(
    project: Project,
    runner: CliRunner,
) -> None:
    """Other git-wt commands can run while update-locals waits at its prompt."""
    path = make_worktree(project, "u/test/feat")
    (path / ".env").write_text("A=2\n")
    result = runner.invoke(cli, ["update-locals"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (path / ".env").read_text() == "A=1\n"


def test_changes_at_the_prompt_stop_the_sync(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A plan that changes while the prompt waits writes nothing."""
    target = make_worktree(project, "u/test/feat") / ".env"
    target.write_text("A=2\n")

    def confirm(*_args: object, **_kwargs: object) -> bool:
        make_worktree(project, "u/test/late")
        return True

    monkeypatch.setattr(click, "confirm", confirm)
    result = runner.invoke(cli, ["update-locals"])
    assert result.exit_code == ExitCode.FAILURE
    assert "changed meanwhile" in result.output
    assert target.read_text() == "A=2\n"


def test_filesystem_errors_are_reported_cleanly(
    project: Project,
    runner: CliRunner,
) -> None:
    """An OSError ends the command with an Error line, not a traceback."""
    path = make_worktree(project, "u/test/feat")
    (path / ".env").mkdir()
    result = runner.invoke(cli, ["update-locals"], input="y\n")
    assert result.exit_code == ExitCode.FAILURE
    assert "Error:" in result.output
    assert not isinstance(result.exception, OSError)
