# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt clone``."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt.cli import cli
from git_wt.commands.clone import repo_name
from git_wt.config import DEFAULT_CONFIG, load_config
from git_wt.errors import ExitCode
from git_wt.external_clis import git as git_cli
from git_wt.project import find_project
from tests.conftest import branch_of, git, make_config, push_files, same_path


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:org/repo.git", "repo"),
        ("https://github.com/org/repo", "repo"),
        ("https://github.com/org/repo/", "repo"),
        ("/srv/git/project.git/", "project"),
        ("/srv/git/project/.git", "project"),
        ("../seed", "seed"),
    ],
)
def test_repo_name(url: str, expected: str) -> None:
    """The default path mirrors ``git clone``'s directory naming."""
    assert repo_name(url) == expected


def test_clone_creates_layout(tmp_path: Path, origin: Path, runner: CliRunner) -> None:
    """A clone yields main/, worktrees/, a config, and a set origin/HEAD."""
    root = tmp_path / "proj"
    result = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert result.exit_code == ExitCode.OK, result.output
    assert (root / "main" / "README.md").is_file()
    assert (root / "worktrees").is_dir()
    assert find_project(root / "main").root == root.resolve()
    head = git(root / "main", "symbolic-ref", "refs/remotes/origin/HEAD").strip()
    assert head == "refs/remotes/origin/main"
    assert (root / "git-wt.toml").is_file()
    assert "  cd " in result.output
    assert "git-wt add <name>" in result.output


def test_clone_default_path_from_url(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without PATH the project root is ./<repo-name>."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli, ["clone", str(origin)])
    assert result.exit_code == ExitCode.OK, result.output
    assert (tmp_path / "origin" / "main" / ".git").exists()


@pytest.mark.parametrize("taken_by", ["file", "directory"])
def test_clone_refuses_a_path_that_holds_something(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    taken_by: str,
) -> None:
    """A PATH that is a file or a non-empty directory is never touched."""
    root = tmp_path / "proj"
    kept = root / "keep.txt" if taken_by == "directory" else root
    kept.parent.mkdir(exist_ok=True)
    kept.write_text("x")
    result = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert result.exit_code == ExitCode.FAILURE
    assert "already exists and is not an empty directory" in result.output
    assert kept.read_text() == "x"
    assert not (root / "main").exists()


def test_clone_into_an_empty_directory(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
) -> None:
    """An existing empty PATH is used, as git clone does."""
    root = tmp_path / "proj"
    root.mkdir()
    result = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert result.exit_code == ExitCode.OK, result.output
    assert find_project(root / "main").root == root.resolve()


def test_failed_clone_keeps_an_empty_dir(tmp_path: Path, runner: CliRunner) -> None:
    """A failed clone into an existing empty PATH leaves that directory, empty."""
    root = tmp_path / "proj"
    root.mkdir()
    result = runner.invoke(cli, ["clone", str(tmp_path / "missing.git"), str(root)])
    assert result.exit_code == ExitCode.GIT
    assert root.is_dir()
    assert list(root.iterdir()) == []


def test_clone_failure_leaves_nothing(tmp_path: Path, runner: CliRunner) -> None:
    """A failed git clone removes every directory it created, ancestors included."""
    root = tmp_path / "a" / "b" / "proj"
    result = runner.invoke(cli, ["clone", str(tmp_path / "missing.git"), str(root)])
    assert result.exit_code == ExitCode.GIT
    assert not (tmp_path / "a").exists()


def test_clone_writes_default_config(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
) -> None:
    """Clone writes the shipped default config to the project root, outside main/."""
    push_files(
        origin,
        {
            "mise.toml": "[tools]\n",
            "uv.lock": "",
            "package-lock.json": "{}\n",
            ".envrc": "use mise\n",
            ".gitignore": ".env\n",
        },
    )
    root = tmp_path / "proj"
    result = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert result.exit_code == ExitCode.OK, result.output
    written = root / "git-wt.toml"
    assert written.read_bytes() == DEFAULT_CONFIG.read_bytes()
    assert not (root / "main" / "tooling").exists()


def test_clone_keeps_committed_config(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
) -> None:
    """A config already committed to the repo is used as-is, and none is written."""
    push_files(
        origin,
        {"tooling/git-wt.toml": 'version = 1\n[naming]\ntemplate = "team/{topic}"\n'},
    )
    root = tmp_path / "proj"
    result = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert result.exit_code == ExitCode.OK, result.output
    assert "Found existing" in result.output
    assert (
        load_config(root / "main" / "tooling" / "git-wt.toml").template
        == "team/{topic}"
    )
    assert not (root / "git-wt.toml").exists()


def test_config_survives_git_clean_in_main(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``git clean -fdx`` in main/ leaves the cloned config and its edits in place."""
    root = tmp_path / "proj"
    result = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert result.exit_code == ExitCode.OK, result.output
    (root / "git-wt.toml").write_text(make_config(template="team/{topic}"))
    git(root / "main", "clean", "-fdx")
    monkeypatch.chdir(root / "main")
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(root / "worktrees" / "team" / "feat") == "team/feat"


@pytest.mark.parametrize(
    ("rel", "hint"),
    [
        (".worktreeinclude", ".worktreeinclude found"),
        (".claude/settings.json", "  git-wt code-agent enable claude-code"),
    ],
)
def test_clone_hints_at_follow_ups(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    rel: str,
    hint: str,
) -> None:
    """A .worktreeinclude gets a migration hint; a .claude/ the command to enable."""
    push_files(origin, {rel: "{}\n"})
    result = runner.invoke(cli, ["clone", str(origin), str(tmp_path / "proj")])
    assert result.exit_code == ExitCode.OK, result.output
    assert hint in result.output


def test_clone_requests_cd_into_main(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    cd_file: Path,
) -> None:
    """With the shell integration, clone moves the shell into main/."""
    root = tmp_path / "proj"
    result = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), root / "main")
    assert "  cd " not in result.output
    assert "git-wt add <name>" in result.output


def test_clone_relative_url(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relative URL is read from the working directory, as git clone does."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli, ["clone", f"./{origin.name}", "proj"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (tmp_path / "proj" / "main" / "README.md").is_file()


@pytest.mark.parametrize(
    ("version_output", "expected"),
    [
        ("git version 2.47.9", False),
        ("git version 2.48.0", True),
        ("git version 2.48.1 (Apple Git-155)", True),
        ("unknown", False),
    ],
)
def test_supports_relative_worktrees_version_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    version_output: str,
    *,
    expected: bool,
) -> None:
    """Relative worktree support requires Git 2.48 or newer."""
    monkeypatch.setattr("git_wt.external_clis.git.version", lambda: version_output)
    assert git_cli.supports_relative_worktrees() is expected


def test_clone_records_root_and_enables_relative_worktrees(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Clone records git-wt.project-root and enables relative worktrees on Git 2.48+."""
    monkeypatch.setattr(
        "git_wt.external_clis.git.version",
        lambda: "git version 2.48.0",
    )
    root = tmp_path / "proj"
    result = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert result.exit_code == ExitCode.OK, result.output
    recorded = git(root / "main", "config", "--local", "--get", "git-wt.project-root")
    assert same_path(recorded.strip(), root)
    rel = git(root / "main", "config", "--local", "--get", "worktree.useRelativePaths")
    assert rel.strip() == "true"


def test_clone_skips_relative_worktrees_on_older_git(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Git older than 2.48, clone skips worktree.useRelativePaths."""
    monkeypatch.setattr(
        "git_wt.external_clis.git.version",
        lambda: "git version 2.47.9",
    )
    root = tmp_path / "proj"
    result = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert result.exit_code == ExitCode.OK, result.output
    config_text = (root / "main" / ".git" / "config").read_text()
    assert "useRelativePaths" not in config_text
    assert "project-root" in config_text
