# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt add``: naming, base selection, manifest copy, hooks, rollback."""

import errno
import shutil
import signal
from pathlib import Path
from types import FrameType

import click
import pytest
from click.testing import CliRunner

from git_wt import console, task, worktree
from git_wt.cli import cli
from git_wt.console import tilde_path
from git_wt.errors import ExitCode
from git_wt.external_clis.git import branch_delete
from git_wt.project import Project
from git_wt.providers import github
from git_wt.task import Task
from tests.conftest import (
    FORK_PR_BRANCH,
    SAME_REPO_PR_BRANCH,
    assert_rolled_back,
    branch_of,
    gh_calls,
    git,
    local_branches,
    make_config,
    make_pr_worktree,
    make_provider_config,
    make_task,
    make_task_member,
    mode,
    publish_pull_request,
    push_files,
    same_path,
    upstream_of,
    write_config,
    write_files,
    write_script,
)

SECRET_MODE = 0o600

pytestmark = pytest.mark.usefixtures("in_main")


def test_add_under_a_dangling_symlink_says_why(
    project: Project,
    runner: CliRunner,
) -> None:
    """A folder above the new worktree that is a broken link isn't 'already exists'."""
    (project.worktrees_dir / "release").symlink_to(project.root / "missing")
    result = runner.invoke(cli, ["add", "release/2.4.0"])
    assert result.exit_code != ExitCode.OK
    assert "a folder above it is not a directory" in result.output


def test_add_creates_branch_from_origin_head(
    project: Project,
    runner: CliRunner,
) -> None:
    """A name without a slash expands through the template, from origin/HEAD."""
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path("u/test/feat")
    assert branch_of(path) == "u/test/feat"
    assert git(path, "rev-parse", "HEAD") == git(
        project.main,
        "rev-parse",
        "origin/main",
    )
    assert "Created" in result.output
    assert "u/test/feat" in result.output


def test_add_rejects_a_symlinked_root_config(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A symlink at <root>/git-wt.toml fails with a config error."""
    target = tmp_path / "elsewhere.toml"
    project.local_config_path.rename(target)
    project.local_config_path.symlink_to(target)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.CONFIG
    assert "must be a regular file" in result.output
    assert not project.worktree_path("u/test/feat").exists()


def test_add_sanitizes_names_without_a_slash(
    project: Project,
    runner: CliRunner,
) -> None:
    """Spaces and case are normalized, with a note on stderr."""
    result = runner.invoke(cli, ["add", "Auth Refactor"])
    assert result.exit_code == ExitCode.OK, result.output
    assert 'name normalized to "auth-refactor"' in result.output
    assert project.worktree_path("u/test/auth-refactor").is_dir()


def test_add_checks_out_existing_local_branch(
    project: Project,
    runner: CliRunner,
) -> None:
    """An existing local branch is checked out as is."""
    git(project.main, "branch", "u/test/local", "origin/main")
    result = runner.invoke(cli, ["add", "local"])
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(project.worktree_path("u/test/local")) == "u/test/local"


def assert_nothing_added(project: Project, branch: str) -> None:
    """Check that no worktree and no local ``branch`` were left behind."""
    assert worktree.list_worktrees(project) == []
    assert branch not in local_branches(project)


def add_remote(project: Project, tmp_path: Path, origin: Path, name: str) -> Path:
    """Give main/ a second remote ``name``, a copy of ``origin``; return its path."""
    path = tmp_path / f"{name}.git"
    git(tmp_path, "clone", "-q", "--bare", str(origin), str(path))
    git(project.main, "remote", "add", name, str(path))
    return path


def test_add_refuses_a_pull_request_without_remote(
    project: Project,
    runner: CliRunner,
    pr_gh: Path,
) -> None:
    """A pull request reference needs --remote; gh is never asked."""
    result = runner.invoke(cli, ["add", "pr-7"])
    assert result.exit_code == ExitCode.FAILURE
    assert "names a pull request; pass --remote to check it out" in result.output
    assert gh_calls(pr_gh) == []
    assert worktree.list_worktrees(project) == []


@pytest.mark.parametrize(
    ("name", "branch"),
    [("release/2.4.0", "release/2.4.0"), ("remote", "u/test/remote")],
    ids=["as-given", "templated"],
)
def test_add_refuses_a_remote_branch_without_remote(
    project: Project,
    runner: CliRunner,
    origin: Path,
    name: str,
    branch: str,
) -> None:
    """A branch a remote has needs --remote; the refusal names the remote branch."""
    push_files(origin, {"remote.txt": "x\n"}, branch=branch)
    result = runner.invoke(cli, ["add", name])
    assert result.exit_code == ExitCode.FAILURE
    assert f"origin/{branch} exists; pass --remote to check it out" in result.output
    assert_nothing_added(project, branch)


def test_add_says_when_it_creates_a_new_branch(runner: CliRunner) -> None:
    """A branch made from origin/HEAD is named as new in the output."""
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "created new branch 'u/test/feat' from origin/HEAD" in result.output


def test_add_remote_takes_the_template_branch_first(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """--remote with a bare name checks out the template's branch when it is pushed."""
    push_files(origin, {"mine.txt": "x\n"}, branch="u/test/feat")
    push_files(origin, {"other.txt": "x\n"}, branch="feat")
    result = runner.invoke(cli, ["add", "--remote", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path("u/test/feat")
    assert upstream_of(path) == "origin/u/test/feat"
    assert not project.worktree_path("feat").exists()


def test_add_remote_takes_a_bare_name_as_given(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """--remote skips the naming template, so a top-level branch can be checked out."""
    push_files(origin, {"dev.txt": "x\n"}, branch="develop")
    result = runner.invoke(cli, ["add", "--remote", "develop"])
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path("develop")
    assert upstream_of(path) == "origin/develop"
    assert "created new branch" not in result.output


def test_add_remote_finds_a_branch_on_another_remote(
    project: Project,
    runner: CliRunner,
    origin: Path,
    tmp_path: Path,
) -> None:
    """--remote fetches every remote, not only origin."""
    internal = add_remote(project, tmp_path, origin, "internal")
    push_files(internal, {"proto.txt": "x\n"}, branch="carina/proto")
    result = runner.invoke(cli, ["add", "-r", "carina/proto"])
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path("carina/proto")
    assert upstream_of(path) == "internal/carina/proto"
    assert (path / "proto.txt").is_file()


def test_add_remote_suggests_a_close_remote_branch(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """A name no remote has fails, naming remote branches that end alike."""
    push_files(origin, {"proto.txt": "x\n"}, branch="carina/proto")
    result = runner.invoke(cli, ["add", "--remote", "internal/carina/proto"])
    assert result.exit_code == ExitCode.FAILURE
    assert (
        "no remote has branch 'internal/carina/proto'; "
        "did you mean carina/proto (origin)?"
    ) in result.output
    assert_nothing_added(project, "internal/carina/proto")


def test_add_remote_refuses_a_branch_on_several_remotes(
    project: Project,
    runner: CliRunner,
    origin: Path,
    tmp_path: Path,
) -> None:
    """Two remotes with the branch leave the choice to the user."""
    push_files(origin, {"x.txt": "x\n"}, branch="shared/x")
    add_remote(project, tmp_path, origin, "mirror")
    result = runner.invoke(cli, ["add", "--remote", "shared/x"])
    assert result.exit_code == ExitCode.FAILURE
    assert "exists on several remotes" in result.output
    assert_nothing_added(project, "shared/x")


def test_add_remote_checks_the_local_branch_tracks_the_remote_one(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """A local branch of that name must track it; one made locally is refused."""
    push_files(origin, {"x.txt": "x\n"}, branch="feat/x")
    git(project.main, "fetch", "-q", "origin")
    git(project.main, "branch", "feat/x", "origin/main")
    result = runner.invoke(cli, ["add", "--remote", "feat/x"])
    assert result.exit_code == ExitCode.FAILURE
    assert "local branch 'feat/x' does not track a remote branch" in result.output
    assert worktree.list_worktrees(project) == []
    git(project.main, "branch", "-q", "--set-upstream-to", "origin/feat/x", "feat/x")
    result = runner.invoke(cli, ["add", "--remote", "feat/x"])
    assert result.exit_code == ExitCode.OK, result.output


def test_add_remote_takes_a_tracking_branch_a_ref_named_like_its_upstream_shadows(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """A local branch named origin/feat/x leaves feat/x tracking origin/feat/x."""
    push_files(origin, {"x.txt": "x\n"}, branch="feat/x")
    git(project.main, "fetch", "-q", "origin")
    git(project.main, "branch", "-q", "--track", "feat/x", "origin/feat/x")
    git(project.main, "branch", "-q", "origin/feat/x", "origin/main")
    result = runner.invoke(cli, ["add", "--remote", "feat/x"])
    assert result.exit_code == ExitCode.OK, result.output


def test_add_remote_goes_on_when_a_remote_cannot_be_fetched(
    project: Project,
    runner: CliRunner,
    origin: Path,
    tmp_path: Path,
) -> None:
    """A remote that can't be fetched warns; the branch comes from the others."""
    push_files(origin, {"x.txt": "x\n"}, branch="feat/x")
    git(project.main, "remote", "add", "gone", str(tmp_path / "gone.git"))
    result = runner.invoke(cli, ["add", "--remote", "feat/x"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "could not fetch every remote" in result.output
    assert upstream_of(project.worktree_path("feat/x")) == "origin/feat/x"


def test_add_refuses_existing_path(project: Project, runner: CliRunner) -> None:
    """Anything already at the worktree path blocks creation."""
    project.worktree_path("u/test/feat").mkdir(parents=True)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "already exists" in result.output


@pytest.mark.parametrize("name", ["main", "u/test/feat"])
def test_add_refuses_branch_checked_out_elsewhere(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    name: str,
) -> None:
    """A branch checked out in main/ or another worktree gets git-wt's error."""
    elsewhere = str(tmp_path / "elsewhere")
    git(project.main, "worktree", "add", "-q", "-b", "u/test/feat", elsewhere)
    write_config(project, make_config(template="{topic}"))
    result = runner.invoke(cli, ["add", name])
    assert result.exit_code == ExitCode.FAILURE
    assert "already checked out" in result.output


def test_add_after_worktree_deleted_by_hand(
    project: Project,
    runner: CliRunner,
) -> None:
    """A worktree directory deleted by hand does not block adding it again."""
    assert runner.invoke(cli, ["add", "feat"]).exit_code == ExitCode.OK
    path = project.worktree_path("u/test/feat")
    shutil.rmtree(path)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert path.is_dir()


def test_add_over_a_deleted_detached_worktree(
    project: Project,
    runner: CliRunner,
) -> None:
    """A detached worktree deleted by hand at the target path does not block add."""
    path = project.worktree_path("u/test/feat")
    git(project.main, "worktree", "add", "-q", "--detach", str(path), "origin/main")
    shutil.rmtree(path)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(path) == "u/test/feat"


def test_add_copies_manifest_files(project: Project, runner: CliRunner) -> None:
    """Manifest files arrive with their permissions; unmatched files stay behind."""
    write_config(project, make_config(copy=[".env", "config/*.local"]))
    files = {".env": "SECRET=1\n", "config/a.local": "a", "config/b.txt": "b"}
    write_files(project.main, files)
    (project.main / ".env").chmod(SECRET_MODE)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path("u/test/feat")
    assert (path / ".env").read_text() == "SECRET=1\n"
    assert mode(path / ".env") == SECRET_MODE
    assert (path / "config" / "a.local").is_file()
    assert not (path / "config" / "b.txt").exists()
    assert "Copied 2 local file(s)" in result.output


def test_add_runs_post_create_hooks_with_env(
    project: Project,
    runner: CliRunner,
    capfd: pytest.CaptureFixture[str],
) -> None:
    """Hooks run in the worktree with the GIT_WT_* variables; output goes to stderr."""
    record = 'printf "%s|%s|%s" "$GIT_WT_BRANCH" "$GIT_WT_HOOK" "$PWD" > hook.out'
    greet = "printf 'hello from %s\\n' hook"
    write_config(project, make_config(post_create=[record, greet]))
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path("u/test/feat")
    branch, hook, cwd = (path / "hook.out").read_text().split("|")
    assert (branch, hook) == ("u/test/feat", "post_create")
    assert same_path(cwd, path)
    assert "[1/2] $ printf" in result.output
    assert "hello from hook" in capfd.readouterr().err
    assert "post_create hooks complete" in result.output


def test_add_rolls_back_when_hook_fails(project: Project, runner: CliRunner) -> None:
    """A failing hook leaves neither worktree nor branch behind."""
    write_config(project, make_config(post_create=["echo before", "exit 3"]))
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "post_create hook [2/2] exited 3" in result.output
    assert "Rolling back" in result.output
    assert not project.worktree_path("u/test/feat").exists()
    assert "u/test/feat" not in local_branches(project)
    assert worktree.list_worktrees(project) == []


def test_add_rolls_back_when_stderr_is_gone(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hung-up terminal or a closed stderr pipe does not stop the rollback."""
    write_config(project, make_config(post_create=["false"]))

    def echo(_message: str = "", *, err: bool = False) -> None:
        if err:
            raise OSError(errno.EIO, "Input/output error")

    monkeypatch.setattr(click, "echo", echo)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code != ExitCode.OK
    assert not project.worktree_path("u/test/feat").exists()
    assert "u/test/feat" not in local_branches(project)


def test_add_rollback_keeps_preexisting_branch(
    project: Project,
    runner: CliRunner,
) -> None:
    """Rollback only deletes a branch it created."""
    git(project.main, "branch", "u/test/keep", "origin/main")
    write_config(project, make_config(post_create=["false"]))
    result = runner.invoke(cli, ["add", "keep"])
    assert result.exit_code == ExitCode.FAILURE
    assert not project.worktree_path("u/test/keep").exists()
    assert "u/test/keep" in local_branches(project)


def test_add_no_hooks_skips_post_create(project: Project, runner: CliRunner) -> None:
    """``--no-hooks`` skips the hook list entirely."""
    write_config(project, make_config(post_create=["false"]))
    result = runner.invoke(cli, ["add", "feat", "--no-hooks"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "post_create" not in result.output


def test_add_config_error_exit_code(project: Project, runner: CliRunner) -> None:
    """Config problems exit with the config code."""
    write_config(project, "version = 1\n[naming]\ntemplate = 3\n")
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.CONFIG
    assert "'naming.template' must be a string" in result.output


def test_add_fails_without_git_identity(project: Project, runner: CliRunner) -> None:
    """An unset user.name is an error that shows the fix."""
    git(project.main, "config", "--unset", "user.name")
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "git user.name is not set" in result.output


def test_add_outside_project(
    tmp_path: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside a project the clone hint is printed."""
    monkeypatch.chdir(tmp_path)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "Not a git-wt managed project" in result.output


def test_add_requires_name(runner: CliRunner) -> None:
    """The name argument is mandatory."""
    assert runner.invoke(cli, ["add"]).exit_code == ExitCode.USAGE


def test_add_prints_cd_hint(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the shell integration, add ends with the cd to run and the rc line."""
    monkeypatch.setenv("SHELL", "/bin/zsh")
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert f"  cd {tilde_path(project.worktree_path('u/test/feat'))}" in result.output
    assert 'eval "$(git-wt shell-init zsh)"' in result.stderr


def test_add_requests_cd(project: Project, runner: CliRunner, cd_file: Path) -> None:
    """With the shell integration, add asks the shell to cd and prints no hint."""
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), project.worktree_path("u/test/feat"))
    assert "  cd " not in result.output


def test_failed_add_requests_no_cd(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
) -> None:
    """A rolled-back add leaves the shell where it is."""
    write_config(project, make_config(post_create=["exit 3"]))
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert cd_file.read_text() == ""


@pytest.mark.usefixtures("cd_file")
def test_hooks_do_not_see_the_cd_file(project: Project, runner: CliRunner) -> None:
    """post_create commands run without the shell integration's cd file."""
    hook = 'printf "%s" "${GIT_WT_CD_FILE-unset}" > seen.txt'
    write_config(project, make_config(post_create=[hook]))
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    seen = project.worktree_path("u/test/feat") / "seen.txt"
    assert seen.read_text() == "unset"


def test_new_branch_has_no_upstream(project: Project, runner: CliRunner) -> None:
    """A branch created from origin/HEAD does not track the default branch."""
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "branch.u/test/feat.merge" not in git(project.main, "config", "--list")


def test_add_rolls_back_a_failed_checkout(project: Project, runner: CliRunner) -> None:
    """A git checkout that fails after creating the branch is fully undone."""
    write_script(project.main / ".git" / "hooks" / "post-checkout", "exit 1")
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.GIT
    assert "Rolling back" in result.output
    assert not project.worktree_path("u/test/feat").exists()
    assert not (project.worktrees_dir / "u").exists()
    assert "u/test/feat" not in local_branches(project)
    assert worktree.list_worktrees(project) == []


def test_add_rolls_back_a_locked_worktree(project: Project, runner: CliRunner) -> None:
    """Rollback removes the new worktree and branch even when the worktree is locked."""
    lock = 'git worktree lock --reason initializing "$GIT_WT_WORKTREE"'
    write_config(project, make_config(post_create=[lock, "false"]))
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "rollback could not" not in result.output
    assert "u/test/feat" not in local_branches(project)
    assert worktree.list_worktrees(project) == []


def test_add_reports_a_dangling_origin_head(
    project: Project,
    runner: CliRunner,
) -> None:
    """origin/HEAD pointing at a missing branch gets the set-head hint."""
    git(
        project.main,
        "symbolic-ref",
        "refs/remotes/origin/HEAD",
        "refs/remotes/origin/gone",
    )
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.GIT
    assert "origin/HEAD points at refs/remotes/origin/gone" in result.output
    assert "git remote set-head origin --auto" in result.output
    assert "Rolling back" not in result.output
    assert list(project.worktrees_dir.iterdir()) == []


@pytest.mark.parametrize("below", ["", "/more"], ids=["last", "inner"])
def test_add_rolls_back_folders_when_the_place_cannot_be_made(
    project: Project,
    runner: CliRunner,
    below: str,
) -> None:
    """A worktree folder that can't be made leaves no folders above it."""
    result = runner.invoke(cli, ["add", f"deep/{'x' * 300}{below}"])
    assert result.exit_code == ExitCode.FAILURE
    assert "cannot create" in result.output
    assert list(project.worktrees_dir.iterdir()) == []


def test_add_reports_the_empty_folder_of_an_interrupted_add(
    project: Project,
    runner: CliRunner,
) -> None:
    """An empty folder git doesn't list blocks the add; the error says to remove it."""
    project.worktree_path("u/test/feat").mkdir(parents=True)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "if no git-wt command is using it, remove it: rmdir" in result.output


def test_broken_git_config_is_reported(project: Project, runner: CliRunner) -> None:
    """A git config that git cannot parse is a git error, not a missing user.name."""
    with (project.main / ".git" / "config").open("a") as handle:
        handle.write("[broken\n")
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.GIT
    assert "git config failed" in result.output


def test_add_keeps_the_worktree_when_stdout_is_gone(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reader that stops early, as `| head -1` does, does not undo the add."""
    write_config(project, make_config(post_create=["true"]))

    def echo(_message: str = "", *, err: bool = False) -> None:
        if not err:
            raise BrokenPipeError(errno.EPIPE, "Broken pipe")

    monkeypatch.setattr(click, "echo", echo)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK
    assert project.worktree_path("u/test/feat").is_dir()


def test_add_keeps_a_missing_worktree_registered_elsewhere(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A moved worktree of the branch is refused, and stays repairable."""
    moved = tmp_path / "moved"
    git(project.main, "worktree", "add", "-q", "-b", "u/test/feat", str(tmp_path / "a"))
    (tmp_path / "a").rename(moved)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "already checked out" in result.output
    git(project.main, "worktree", "repair", str(moved))
    assert branch_of(moved) == "u/test/feat"


def test_add_after_a_branch_named_origin_head(
    project: Project,
    runner: CliRunner,
) -> None:
    """A local branch named origin/HEAD does not break new branches."""
    git(project.main, "branch", "origin/HEAD", "origin/main")
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output


def test_rollback_finishes_before_a_signal_lands(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A signal that arrives during rollback takes effect once rollback is done."""
    write_config(project, make_config(post_create=["false"]))

    def delete(main: Path, branch: str) -> None:
        signal.raise_signal(signal.SIGTERM)
        branch_delete(main, branch)

    def stop(signum: int, _frame: FrameType | None) -> None:
        raise SystemExit(128 + signum)

    monkeypatch.setattr("git_wt.external_clis.git.branch_delete", delete)
    previous = signal.signal(signal.SIGTERM, stop)
    try:
        result = runner.invoke(cli, ["add", "feat"])
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert result.exit_code == 128 + signal.SIGTERM
    assert "u/test/feat" not in local_branches(project)


def test_add_keeps_detached_commits_of_a_deleted_worktree(
    project: Project,
    runner: CliRunner,
) -> None:
    """A deleted detached worktree with commits on no branch blocks the add."""
    path = project.worktree_path("u/test/feat")
    git(project.main, "worktree", "add", "-q", "--detach", str(path), "origin/main")
    write_files(path, {"wip.txt": "wip"})
    git(path, "add", "wip.txt")
    git(path, "commit", "-q", "-m", "wip")
    shutil.rmtree(path)
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "git branch <name>" in result.output


def test_add_ignores_the_repository_git_hooks_point_at(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """GIT_DIR and GIT_INDEX_FILE, as git sets them for its hooks, are ignored."""
    other = tmp_path / "other"
    git(tmp_path, "init", "-q", str(other))
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    result = runner.invoke(cli, ["add", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "u/test/feat" in local_branches(project)


def checkout_calls(log: Path) -> list[tuple[Path, str]]:
    """Return the ``gh pr checkout`` calls in ``log``."""
    return [call for call in gh_calls(log) if call[1].startswith("pr checkout ")]


def test_add_checks_out_a_pull_request_from_a_fork(
    project: Project,
    runner: CliRunner,
    origin: Path,
    pr_gh: Path,
) -> None:
    """Only the new worktree sees gh's checkout; git-wt records the PR there."""
    head = publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    main_status = git(project.main, "status", "--porcelain")
    result = runner.invoke(cli, ["add", "--remote", "7"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "(pull request #7)" in result.output
    path = project.worktree_path(FORK_PR_BRANCH)
    assert branch_of(path) == FORK_PR_BRANCH
    assert git(path, "rev-parse", "HEAD").strip() == head
    assert (path / "fix.txt").read_text() == "fix\n"
    assert git(path, "status", "--porcelain") == ""
    assert branch_of(project.main) == "main"
    assert git(project.main, "status", "--porcelain") == main_status
    config = git(project.main, "config", "--get-regexp", r"^branch\.pr/")
    assert config.splitlines() == [
        f"branch.{FORK_PR_BRANCH}.remote https://github.com/alice/r.git",
        f"branch.{FORK_PR_BRANCH}.merge refs/heads/feature",
        f"branch.{FORK_PR_BRANCH}.git-wt-pr-url https://github.com/o/r/pull/7",
        f"branch.{FORK_PR_BRANCH}.git-wt-pr-head alice:feature",
        f"branch.{FORK_PR_BRANCH}.git-wt-pr-oid {head}",
    ]
    assert checkout_calls(pr_gh) == [
        (path.resolve(), f"pr checkout 7 --branch {FORK_PR_BRANCH}"),
    ]


@pytest.mark.parametrize(
    "name",
    ["pr-7", "https://github.com/O/R/pull/7/files", "alice:feature"],
)
def test_add_takes_every_kind_of_pull_request_reference(
    project: Project,
    runner: CliRunner,
    origin: Path,
    pr_gh: Path,
    name: str,
) -> None:
    """Each way of naming PR 7 checks out its number on the same branch."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    result = runner.invoke(cli, ["add", "--remote", name])
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(project.worktree_path(FORK_PR_BRANCH)) == FORK_PR_BRANCH
    assert [args for _, args in checkout_calls(pr_gh)] == [
        f"pr checkout 7 --branch {FORK_PR_BRANCH}",
    ]


@pytest.mark.usefixtures("pr_gh")
def test_add_checks_out_a_pull_request_from_the_repository(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """A same-repo PR's branch tracks its head branch; the head label is the branch."""
    publish_pull_request(origin, 8, {"same.txt": "same\n"}, head="gh/bob/8/head")
    result = runner.invoke(cli, ["add", "--remote", "8"])
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path(SAME_REPO_PR_BRANCH)
    assert upstream_of(path) == "origin/gh/bob/8/head"
    key = f"branch.{SAME_REPO_PR_BRANCH}.git-wt-pr-head"
    assert git(project.main, "config", key).strip() == "gh/bob/8/head"


def test_add_refuses_a_pull_request_url_of_another_repository(
    project: Project,
    runner: CliRunner,
    pr_gh: Path,
) -> None:
    """A URL is checked against the repository gh uses before anything is made."""
    result = runner.invoke(
        cli,
        ["add", "--remote", "https://github.com/other/r/pull/7"],
    )
    assert result.exit_code == ExitCode.FAILURE
    assert "github.com/other/r is not this project's repository" in result.output
    assert "gh repo set-default" in result.output
    assert checkout_calls(pr_gh) == []
    assert not (project.worktrees_dir / "pr").exists()


def test_a_second_add_of_a_pull_request_is_refused_offline(
    runner: CliRunner,
    origin: Path,
    pr_gh: Path,
) -> None:
    """The recorded checkout answers, and the error says how to get there."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    assert runner.invoke(cli, ["add", "--remote", "7"]).exit_code == ExitCode.OK
    calls = gh_calls(pr_gh)
    result = runner.invoke(cli, ["add", "--remote", "pr-7"])
    assert result.exit_code == ExitCode.FAILURE
    assert "switch to it with: git-wt switch pr-7" in result.output
    assert gh_calls(pr_gh) == calls


def test_add_checks_a_kept_pull_request_branch_out_again(
    project: Project,
    runner: CliRunner,
    origin: Path,
    pr_gh: Path,
) -> None:
    """A PR branch whose worktree is gone is checked out as is, without gh."""
    head = publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    assert runner.invoke(cli, ["add", "--remote", "7"]).exit_code == ExitCode.OK
    path = project.worktree_path(FORK_PR_BRANCH)
    git(project.main, "worktree", "remove", str(path))
    calls = gh_calls(pr_gh)
    result = runner.invoke(cli, ["add", "--remote", "pr-7"])
    assert result.exit_code == ExitCode.OK, result.output
    assert git(path, "rev-parse", "HEAD").strip() == head
    assert gh_calls(pr_gh) == calls


def test_add_by_head_label_asks_gh_which_pull_request_it_is(
    project: Project,
    runner: CliRunner,
    origin: Path,
    pr_gh: Path,
) -> None:
    """A head label is looked up with gh, then the branch recorded for it is reused."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    assert runner.invoke(cli, ["add", "--remote", "7"]).exit_code == ExitCode.OK
    git(project.main, "worktree", "remove", str(project.worktree_path(FORK_PR_BRANCH)))
    calls = len(gh_calls(pr_gh))
    result = runner.invoke(cli, ["add", "--remote", "alice:feature"])
    assert result.exit_code == ExitCode.OK, result.output
    assert [args for _, args in gh_calls(pr_gh)[calls:]] == [
        f"pr view alice:feature --json {github.QUERY_PR_VIEW_JSON_FIELDS}",
    ]


@pytest.mark.usefixtures("pr_gh")
def test_add_suggests_switch_only_for_a_worktree_it_reaches(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """A stray folder at the PR's path, or the PR in main/, gets no switch hint."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    project.worktree_path(FORK_PR_BRANCH).mkdir(parents=True)
    result = runner.invoke(cli, ["add", "--remote", "7"])
    assert result.exit_code == ExitCode.FAILURE
    assert "worktree path already exists" in result.output
    assert "git-wt switch" not in result.output
    project.worktree_path(FORK_PR_BRANCH).rmdir()
    make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    git(project.main, "worktree", "remove", str(project.worktree_path(FORK_PR_BRANCH)))
    git(project.main, "switch", "-q", FORK_PR_BRANCH)
    result = runner.invoke(cli, ["add", "--remote", "7"])
    assert result.exit_code == ExitCode.FAILURE
    assert f"is already checked out at {project.main}" in result.output
    assert "git-wt switch" not in result.output


@pytest.mark.usefixtures("pr_gh")
def test_add_refuses_a_branch_that_holds_another_commit(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """A branch already at the PR's name, not recorded as the PR, stays untouched."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    git(project.main, "branch", FORK_PR_BRANCH, "origin/main")
    tip = git(project.main, "rev-parse", FORK_PR_BRANCH)
    result = runner.invoke(cli, ["add", "--remote", "7"])
    assert result.exit_code == ExitCode.FAILURE
    assert "already exists and does not hold pull request #7" in result.output
    assert git(project.main, "rev-parse", FORK_PR_BRANCH) == tip


@pytest.mark.usefixtures("pr_gh")
def test_a_failed_pull_request_checkout_leaves_no_trace(
    project: Project,
    runner: CliRunner,
    origin: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing gh removes the worktree, the branch, and its records."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    monkeypatch.setenv("FAKE_GH_CHECKOUT_FAILS", "1")
    assert_rolled_back(
        project,
        runner.invoke(cli, ["add", "--remote", "7"]),
        FORK_PR_BRANCH,
    )


@pytest.mark.usefixtures("pr_gh")
def test_a_failed_hook_rolls_a_same_repo_pull_request_back(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """post_create runs for a PR from the repository itself; its failure rolls back."""
    publish_pull_request(origin, 8, {"same.txt": "same\n"}, head="gh/bob/8/head")
    write_config(project, make_config(post_create=["false"]))
    result = runner.invoke(cli, ["add", "--remote", "8"])
    assert_rolled_back(project, result, SAME_REPO_PR_BRANCH)


@pytest.fixture
def fork_with_hook(project: Project, origin: Path) -> Path:
    """Publish fork PR 7 and configure a hook; return the file the hook writes."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    write_config(project, make_config(post_create=["touch ran"]))
    return project.worktree_path(FORK_PR_BRANCH) / "ran"


@pytest.mark.usefixtures("pr_gh")
def test_add_skips_a_forks_hooks_without_a_terminal(
    runner: CliRunner,
    fork_with_hook: Path,
) -> None:
    """With no terminal to ask on, a fork's post_create hooks do not run."""
    result = runner.invoke(cli, ["add", "--remote", "7"])
    assert result.exit_code == ExitCode.OK, result.output
    note = "skipped your post_create hooks, which would run code from alice's fork"
    assert note in result.output
    assert not fork_with_hook.exists()


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make git-wt see a terminal on stdin, so it asks its questions."""
    monkeypatch.setattr(console, "stdin_is_terminal", lambda: True)


@pytest.mark.usefixtures("pr_gh", "terminal", "prompt_checks_lock")
def test_add_runs_a_forks_hooks_after_a_yes_asked_without_the_lock(
    runner: CliRunner,
    fork_with_hook: Path,
) -> None:
    """The question waits while the project lock is free; a yes runs the hooks."""
    result = runner.invoke(cli, ["add", "--remote", "7"])
    assert result.exit_code == ExitCode.OK, result.output
    assert fork_with_hook.exists()


@pytest.mark.usefixtures("pr_gh", "terminal")
def test_add_skips_a_forks_hooks_after_a_no(
    runner: CliRunner,
    fork_with_hook: Path,
) -> None:
    """A no keeps the new worktree and skips the hooks."""
    result = runner.invoke(cli, ["add", "--remote", "7"], input="n\n")
    assert result.exit_code == ExitCode.OK, result.output
    assert "Run your post_create hooks on code from alice's fork?" in result.output
    assert "skipped your post_create hooks" in result.output
    assert not fork_with_hook.exists()
    assert fork_with_hook.parent.is_dir()


@pytest.mark.usefixtures("pr_gh", "terminal")
def test_a_forks_failing_hook_only_warns(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """A hook that fails after a yes warns; the checked-out worktree stays."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    write_config(project, make_config(post_create=["false"]))
    result = runner.invoke(cli, ["add", "--remote", "7"], input="y\n")
    assert result.exit_code == ExitCode.OK, result.output
    assert "(the worktree stays)" in result.output
    assert project.worktree_path(FORK_PR_BRANCH).is_dir()


@pytest.mark.usefixtures("pr_gh", "terminal")
def test_no_hooks_asks_nothing_for_a_fork(
    runner: CliRunner,
    fork_with_hook: Path,
) -> None:
    """--no-hooks skips a fork's hooks without a question or a note."""
    result = runner.invoke(cli, ["add", "--remote", "7", "--no-hooks"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "post_create" not in result.output
    assert not fork_with_hook.exists()


@pytest.mark.usefixtures("gh_missing")
def test_add_of_a_pull_request_needs_gh(project: Project, runner: CliRunner) -> None:
    """Without gh, a pull request cannot be looked up, and nothing is made."""
    write_config(project, make_provider_config("github"))
    result = runner.invoke(cli, ["add", "--remote", "7"])
    assert result.exit_code == ExitCode.FAILURE
    assert "gh is not installed" in result.output
    assert not (project.worktrees_dir / "pr").exists()


@pytest.mark.usefixtures("pr_gh")
def test_add_of_an_unknown_pull_request(project: Project, runner: CliRunner) -> None:
    """The answer gh gives for a pull request that does not exist is shown."""
    result = runner.invoke(cli, ["add", "--remote", "99"])
    assert result.exit_code == ExitCode.FAILURE
    assert "no pull requests found" in result.output
    assert not (project.worktrees_dir / "pr").exists()


def test_plain_names_never_ask_gh(runner: CliRunner, pr_gh: Path) -> None:
    """Only a pull request reference makes add call gh."""
    assert runner.invoke(cli, ["add", "feat"]).exit_code == ExitCode.OK
    assert gh_calls(pr_gh) == []


def test_add_task_creates_the_task_folder(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    cd_file: Path,
) -> None:
    """--task puts the worktree in a new task folder and moves the shell there."""
    folder = tmp_path / "tasks" / "fix-login"
    result = runner.invoke(cli, ["add", "fix-login", "--task", str(folder)])
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(folder / "proj") == "u/test/fix-login"
    assert task.task_at(folder) == Task(
        folder.resolve(),
        (project.root.resolve(),),
    )
    assert not any(project.worktrees_dir.iterdir())
    assert same_path(cd_file.read_text(), folder)


def test_add_task_normalizes_a_new_folder_name(
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A new task folder's name is normalized, with a note."""
    result = runner.invoke(
        cli,
        ["add", "fix-login", "--task", str(tmp_path / "Login Page")],
    )
    assert result.exit_code == ExitCode.OK, result.output
    assert 'name normalized to "login-page" (was "Login Page")' in result.output
    assert branch_of(tmp_path / "login-page" / "proj") == "u/test/fix-login"
    assert not (tmp_path / "Login Page").exists()


def test_add_task_joins_with_a_normalized_name(
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A name that normalizes to the task's topic joins the task."""
    folder = make_task(tmp_path / "fix-login")
    result = runner.invoke(cli, ["add", "Fix-Login", "--task", str(folder)])
    assert result.exit_code == ExitCode.OK, result.output
    assert 'name normalized to "fix-login"' in result.output
    assert branch_of(folder / "proj") == "u/test/fix-login"


def test_add_task_sets_the_branch_from_name(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """NAME sets the branch, whatever the task folder's name; remove deletes it."""
    folder = make_task(tmp_path / "fix-login")
    result = runner.invoke(cli, ["add", "other", "--task", str(folder)])
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(folder / "proj") == "u/test/other"
    result = runner.invoke(cli, ["remove", "other"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "u/test/other" not in local_branches(project)


@pytest.mark.parametrize("name", ["7", "#7", "pr-7"])
def test_add_task_refuses_a_pull_request(
    runner: CliRunner,
    tmp_path: Path,
    pr_gh: Path,
    name: str,
) -> None:
    """A pull request can't join a task, and gh is never asked about it."""
    folder = tmp_path / "fix-login"
    result = runner.invoke(cli, ["add", name, "--task", str(folder)])
    assert result.exit_code == ExitCode.FAILURE
    assert "is a pull/merge request, which can't go in a task folder" in result.output
    assert not folder.exists()
    assert gh_calls(pr_gh) == []


def test_add_task_uses_a_slashed_name_verbatim(
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A slashed name is the branch, as without --task."""
    folder = tmp_path / "fix-login"
    result = runner.invoke(cli, ["add", "feat/fix-login", "--task", str(folder)])
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(folder / "proj") == "feat/fix-login"


def test_add_task_refuses_a_folder_inside_the_project(
    project: Project,
    runner: CliRunner,
) -> None:
    """A relative --task from main/ would land inside the project and is refused."""
    result = runner.invoke(cli, ["add", "fix-login", "--task", "fix-login"])
    assert result.exit_code == ExitCode.FAILURE
    assert "is inside the git-wt managed project" in result.output
    assert not (project.main / "fix-login").exists()


def test_add_task_failure_rolls_back_a_new_task(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A failed create leaves no task folder it made."""
    write_config(project, make_config(post_create=["false"]))
    folder = tmp_path / "fix-login"
    result = runner.invoke(cli, ["add", "fix-login", "--task", str(folder)])
    assert result.exit_code == ExitCode.FAILURE
    assert "Rolling back" in result.output
    assert not folder.exists()


def test_add_task_refuses_the_place_of_a_moved_task(
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """--task at a moved task's old place leaves the moved worktree's state alone."""
    folder = tmp_path / "fix-login"
    result = runner.invoke(cli, ["add", "fix-login", "--task", str(folder)])
    assert result.exit_code == ExitCode.OK, result.output
    write_files(folder / "proj", {"wip.txt": "wip\n"})
    git(folder / "proj", "add", "wip.txt")
    moved = folder.rename(tmp_path / "fix-login-v1")
    result = runner.invoke(cli, ["add", "fix-login", "--task", str(folder)])
    assert result.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in result.output
    assert not folder.exists()
    assert git(moved / "proj", "status", "--porcelain") == "A  wip.txt\n"


def test_add_shows_the_fix_for_a_deleted_task_worktree(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A branch held by a task worktree deleted by hand comes with the fix."""
    folder = make_task(tmp_path / "fix-login")
    member = make_task_member(folder, project, "u/test/fix-login")
    shutil.rmtree(folder)
    result = runner.invoke(cli, ["add", "fix-login"])
    assert result.exit_code == ExitCode.FAILURE
    assert "worktree remove" in result.output
    git(project.main, "worktree", "remove", str(member))
    result = runner.invoke(cli, ["add", "fix-login"])
    assert result.exit_code == ExitCode.OK, result.output


def test_add_preserves_stale_worktree_entry_on_validation_failure(
    project: Project,
    runner: CliRunner,
    origin: Path,
) -> None:
    """A failing remote-branch check does not delete a stale worktree entry."""
    stale_path = project.worktree_path("feat/stale")
    git(project.main, "worktree", "add", "-q", "--detach", str(stale_path))
    shutil.rmtree(stale_path)

    missing = runner.invoke(cli, ["add", "--remote", "feat/stale"])
    assert missing.exit_code == ExitCode.FAILURE
    assert "no remote has branch 'feat/stale'" in missing.output
    assert worktree.worktree_at_path(project, stale_path) is not None

    push_files(origin, {"r.txt": "r\n"}, branch="feat/stale")
    needs_remote = runner.invoke(cli, ["add", "feat/stale"])
    assert needs_remote.exit_code == ExitCode.FAILURE
    assert "pass --remote" in needs_remote.output
    assert worktree.worktree_at_path(project, stale_path) is not None


@pytest.mark.parametrize("branch", ["_", "a._"])
def test_add_remote_accepts_unsanitizable_bare_branch_name(
    project: Project,
    runner: CliRunner,
    origin: Path,
    cd_file: Path,
    branch: str,
) -> None:
    """Bare remote branches whose templated form is invalid still work end-to-end."""
    push_files(origin, {"u.txt": "u\n"}, branch=branch)
    added = runner.invoke(cli, ["add", "--remote", branch])
    assert added.exit_code == ExitCode.OK, added.output
    wt_path = project.worktree_path(branch)
    assert branch_of(wt_path) == branch
    assert upstream_of(wt_path) == f"origin/{branch}"

    wt = worktree.worktree_at_path(project, wt_path)
    assert wt is not None
    templated_ids = worktree.worktree_ids(
        project,
        worktree.list_worktrees(project),
        "u/{git_user_first_name}/{topic}",
    )
    assert templated_ids[wt] == (branch,)

    switched = runner.invoke(cli, ["switch", branch])
    assert switched.exit_code == ExitCode.OK, switched.output
    assert same_path(cd_file.read_text(), wt_path)

    removed = runner.invoke(cli, ["remove", branch])
    assert removed.exit_code == ExitCode.OK, removed.output
    assert branch not in local_branches(project)
