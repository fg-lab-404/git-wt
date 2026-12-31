# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for submodules: cloned from main/'s copy, moved on pull, kept on remove."""

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner, Result

from git_wt import submodules, worktree
from git_wt.cli import cli
from git_wt.config import load_project_config
from git_wt.console import short_sha
from git_wt.errors import ExitCode, GitWtError
from git_wt.project import Project
from git_wt.worktree import RemovalOptions
from tests.conftest import (
    FORK_PR_BRANCH,
    SAME_REPO_PR_BRANCH,
    SUBMODULE,
    SubmoduleRepo,
    assert_rolled_back,
    branch_of,
    commit_files,
    commit_on_side_branch,
    git,
    head_of,
    local_branches,
    publish_pull_request,
    push_files,
    write_files,
)

pytestmark = pytest.mark.usefixtures("in_main")

TOPIC = "feat/lib-work"
SAME_REPO_HEAD = "gh/bob/8/head"


def refs(checkout: Path, *patterns: str) -> list[str]:
    """Return each ref under ``patterns`` in ``checkout``, with its target."""
    fmt = "--format=%(refname) %(objectname) %(symref)"
    return git(checkout, "for-each-ref", fmt, *patterns).splitlines()


def submodule_config(project: Project) -> str:
    """Return main/'s ``submodule.*`` git config."""
    return git(project.main, "config", "--get-regexp", r"^submodule\.")


def add(runner: CliRunner, *args: str) -> Result:
    """Run ``git-wt add <args>`` and check it succeeded."""
    result = runner.invoke(cli, ["add", *args])
    assert result.exit_code == ExitCode.OK, result.output
    return result


def bump_pull_request(
    origin: Path,
    number: int,
    commit: str,
    head: str | None = None,
) -> None:
    """Publish pull request ``number``, whose head points the submodule at ``commit``.

    ``head`` is as for ``publish_pull_request``.
    """
    files = {f"pr{number}.txt": "change\n"}
    publish_pull_request(
        origin,
        number,
        files,
        head=head,
        submodule_path_to_commit={SUBMODULE: commit},
    )


@pytest.mark.usefixtures("pr_gh")
@pytest.mark.parametrize(
    "pull_request",
    [(8, SAME_REPO_HEAD, SAME_REPO_PR_BRANCH), (7, None, FORK_PR_BRANCH)],
    ids=["same-repo", "fork"],
)
def test_add_checks_out_a_pull_requests_submodule_on_its_branch(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
    pull_request: tuple[int, str | None, str],
) -> None:
    """A PR that moves the submodule gets it at the PR's commit, on the PR's branch.

    ``pull_request`` is its number, head label, and branch. main/'s copy fetches
    the commit it lacked; main/'s config stays as it was.
    """
    number, head, branch = pull_request
    config = submodule_config(project)
    bump_pull_request(origin, number, submodule.second, head)
    result = add(runner, "--remote", str(number))
    lib = project.worktree_path(branch) / SUBMODULE
    assert head_of(lib) == submodule.second
    assert branch_of(lib) == branch
    assert f"Checked out submodule {SUBMODULE} at {short_sha(submodule.second)}" in (
        result.output
    )
    main_copy = project.main / SUBMODULE
    assert git(main_copy, "cat-file", "-t", submodule.second).strip() == "commit"
    assert submodule_config(project) == config


def test_add_clones_main_s_copy_with_its_remote(
    project: Project,
    runner: CliRunner,
    submodule: SubmoduleRepo,
) -> None:
    """The clone shares main/'s objects and has its remote, but none of its branches.

    main/'s copy has a local branch with a commit on no remote; the clone shows
    neither as a branch nor as a remote-tracking ref.
    """
    main_copy = project.main / SUBMODULE
    git(main_copy, "checkout", "-q", "-b", "local-work")
    commit_files(main_copy, {"mine.txt": "mine\n"})
    add(runner, TOPIC)
    lib = project.worktree_path(TOPIC) / SUBMODULE
    assert head_of(lib) == submodule.first
    assert refs(lib, "refs/heads/") == [f"refs/heads/{TOPIC} {submodule.first} "]
    assert git(lib, "remote", "get-url", "origin").strip() == str(submodule.origin)
    assert refs(lib, "refs/remotes/") == refs(main_copy, "refs/remotes/")
    assert f"branch.{TOPIC}.merge" not in git(lib, "config", "--list")
    blob = git(lib, "rev-parse", "HEAD:lib.txt").strip()
    objects = Path(git(lib, "rev-parse", "--git-path", "objects").strip())
    main_objects = Path(git(main_copy, "rev-parse", "--git-path", "objects").strip())
    relative = Path(blob[:2]) / blob[2:]
    clone_object = (lib / objects / relative).stat()
    assert clone_object.st_ino == (main_copy / main_objects / relative).stat().st_ino


@pytest.mark.usefixtures("submodule")
@pytest.mark.parametrize(
    "turn_off",
    [
        ("submodule", "deinit", "-q", "-f", SUBMODULE),
        ("config", f"submodule.{SUBMODULE}.active", "false"),
    ],
    ids=["deinit", "inactive"],
)
def test_add_leaves_a_submodule_main_has_not_checked_out_empty(
    project: Project,
    runner: CliRunner,
    origin: Path,
    turn_off: tuple[str, ...],
) -> None:
    """A submodule main/ deinitialized or marked inactive stays empty.

    There is nothing to clone; the add notes it, and main/ keeps its config.
    """
    git(project.main, *turn_off)
    config = submodule_config(project)
    result = add(runner, TOPIC)
    lib = project.worktree_path(TOPIC) / SUBMODULE
    assert list(lib.iterdir()) == []
    assert f"left submodule {SUBMODULE} empty" in result.output
    assert submodule_config(project) == config
    assert git(project.main, "remote", "get-url", "origin").strip() == str(origin)


@pytest.mark.usefixtures("submodule")
def test_add_leaves_a_submodule_whose_copy_has_no_origin_empty(
    project: Project,
    runner: CliRunner,
) -> None:
    """A copy in main/ whose remote has another name leaves the submodule empty."""
    git(project.main / SUBMODULE, "remote", "rename", "origin", "upstream")
    result = add(runner, TOPIC)
    lib = project.worktree_path(TOPIC) / SUBMODULE
    assert list(lib.iterdir()) == []
    assert "main/'s copy has no remote named origin" in result.output


def test_add_checks_out_a_submodule_whose_update_is_none(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """``update = none`` does not keep main/'s checked-out submodule out of the add.

    main/'s own remote and branches stay as they were.
    """
    git(project.main, "branch", "keep")
    git(project.main, "config", f"submodule.{SUBMODULE}.update", "none")
    remote_refs = refs(project.main, "refs/remotes/")
    add(runner, TOPIC)
    lib = project.worktree_path(TOPIC) / SUBMODULE
    assert head_of(lib) == submodule.first
    assert git(project.main, "remote", "get-url", "origin").strip() == str(origin)
    assert refs(project.main, "refs/remotes/") == remote_refs
    assert "keep" in local_branches(project)


@pytest.mark.usefixtures("pr_gh")
def test_a_submodule_commit_nowhere_rolls_the_add_back(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """A commit neither main/'s copy nor its remote has rolls the add back."""
    bump_pull_request(origin, 8, "1" * len(submodule.first), SAME_REPO_HEAD)
    result = runner.invoke(cli, ["add", "--remote", "8"])
    assert_rolled_back(project, result, SAME_REPO_PR_BRANCH, ExitCode.GIT)


def worktree_admin_dirs(project: Project) -> list[str]:
    """Return the names under main/.git/worktrees/."""
    admin = project.main / ".git" / "worktrees"
    return sorted(path.name for path in admin.iterdir()) if admin.is_dir() else []


def leave_as_is(checkout: Path) -> None:
    """Change nothing in ``checkout``."""


def empty_out(checkout: Path) -> None:
    """Delete the files of the submodule at ``checkout``; git keeps its repository."""
    shutil.rmtree(checkout)
    checkout.mkdir()


def move_to_remote_main(checkout: Path) -> None:
    """Reset ``checkout`` to its remote's main, a commit the worktree doesn't pin."""
    git(checkout, "fetch", "-q", "origin")
    git(checkout, "reset", "-q", "--hard", "origin/main")


@pytest.mark.usefixtures("submodule")
@pytest.mark.parametrize(
    "change",
    [leave_as_is, empty_out, move_to_remote_main],
    ids=["checked-out", "emptied", "moved-to-a-remote-commit"],
)
def test_remove_takes_a_worktree_whose_submodule_holds_no_lost_work(
    project: Project,
    runner: CliRunner,
    change: Callable[[Path], None],
) -> None:
    """No --force needed; the submodule's repository goes with the worktree."""
    add(runner, TOPIC)
    change(project.worktree_path(TOPIC) / SUBMODULE)
    result = runner.invoke(cli, ["remove", TOPIC])
    assert result.exit_code == ExitCode.OK, result.output
    assert not project.worktree_path(TOPIC).exists()
    assert worktree_admin_dirs(project) == []


@pytest.mark.usefixtures("submodule")
def test_remove_refuses_local_changes_in_a_submodule(
    project: Project,
    runner: CliRunner,
) -> None:
    """A change in the submodule stops the removal, even one its ignore hides."""
    git(project.main, "config", f"submodule.{SUBMODULE}.ignore", "all")
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    lib = path / SUBMODULE
    write_files(lib, {"scratch.txt": "wip\n"})
    result = runner.invoke(cli, ["remove", TOPIC])
    assert result.exit_code != ExitCode.OK
    assert f"{path} has local changes" in result.output
    assert lib.is_dir()


def stash_a_change(checkout: Path) -> None:
    """Stash an edit to a tracked file in ``checkout``."""
    write_files(checkout, {"lib.txt": "wip\n"})
    git(checkout, "stash", "-q")


def tag_a_commit(checkout: Path) -> None:
    """Commit in ``checkout``, tag the commit, then reset to its parent."""
    commit_files(checkout, {"tagged.txt": "tagged\n"})
    git(checkout, "tag", "kept")
    git(checkout, "reset", "-q", "--hard", "HEAD~1")


@pytest.mark.usefixtures("submodule")
@pytest.mark.parametrize(
    "keep_work",
    [commit_on_side_branch, stash_a_change, tag_a_commit],
    ids=["commit", "stash", "tag"],
)
def test_remove_refuses_submodule_work_on_no_remote_unless_forced(
    project: Project,
    runner: CliRunner,
    keep_work: Callable[[Path], None],
) -> None:
    """A submodule commit, stash, or tag on no remote stops removal; --force wins."""
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    lib = path / SUBMODULE
    keep_work(lib)
    result = runner.invoke(cli, ["remove", TOPIC])
    assert result.exit_code != ExitCode.OK
    assert f"submodule {SUBMODULE} in {path} has commits that are on no remote" in (
        result.output
    )
    assert lib.is_dir()
    forced = runner.invoke(cli, ["remove", "--force", TOPIC])
    assert forced.exit_code == ExitCode.OK, forced.output
    assert worktree_admin_dirs(project) == []


def test_remove_refuses_commits_in_a_repository_gitmodules_does_not_list(
    project: Project,
    runner: CliRunner,
) -> None:
    """A repository added as a submodule entry, with its git directory there, counts."""
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    inner = path / "inner"
    inner.mkdir()
    git(inner, "init", "-q", "-b", "main")
    commit_files(inner, {"inner.txt": "work\n"})
    git(path, "add", "inner")
    git(path, "commit", "-q", "-m", "add inner")
    git(path, "push", "-q", "-u", "origin", f"HEAD:{TOPIC}")
    result = runner.invoke(cli, ["remove", TOPIC])
    assert result.exit_code != ExitCode.OK
    assert f"submodule inner in {path} has commits that are on no remote" in (
        result.output
    )
    assert (inner / ".git").is_dir()
    forced = runner.invoke(cli, ["remove", "--force", TOPIC])
    assert forced.exit_code == ExitCode.OK, forced.output


@pytest.mark.usefixtures("submodule")
def test_a_worktree_deleted_by_hand_keeps_its_submodule_commits(
    project: Project,
    runner: CliRunner,
) -> None:
    """The submodule's repository git still keeps stops add and remove; --force wins."""
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    commit_on_side_branch(path / SUBMODULE)
    shutil.rmtree(path)
    added = runner.invoke(cli, ["add", TOPIC])
    assert added.exit_code != ExitCode.OK
    assert "has commits that are on no remote; push them, or delete them with: " in (
        added.output
    )
    result = runner.invoke(cli, ["remove", TOPIC])
    assert result.exit_code != ExitCode.OK
    assert f"submodule {SUBMODULE} in {path} has commits that are on no remote" in (
        result.output
    )
    forced = runner.invoke(cli, ["remove", "--force", TOPIC])
    assert forced.exit_code == ExitCode.OK, forced.output
    assert worktree_admin_dirs(project) == []


def test_add_skips_a_gitmodules_path_that_leads_out(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """A ``.gitmodules`` entry whose path leads out of the worktree is left out."""
    gitmodules = (project.main / ".gitmodules").read_text()
    stray = '[submodule "stray"]\n\tpath = ../stray\n\turl = ../stray.git\n'
    push_files(origin, {".gitmodules": gitmodules + stray})
    add(runner, TOPIC)
    assert head_of(project.worktree_path(TOPIC) / SUBMODULE) == submodule.first


@pytest.mark.usefixtures("submodule")
def test_remove_refuses_commits_in_an_emptied_submodules_repository_unless_forced(
    project: Project,
    runner: CliRunner,
) -> None:
    """An emptied submodule's repository, which git keeps, holds commits too."""
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    lib = path / SUBMODULE
    commit_on_side_branch(lib)
    empty_out(lib)
    result = runner.invoke(cli, ["remove", TOPIC])
    assert result.exit_code != ExitCode.OK
    assert f"submodule {SUBMODULE} in {path} has commits that are on no remote" in (
        result.output
    )
    assert path.is_dir()
    forced = runner.invoke(cli, ["remove", "--force", TOPIC])
    assert forced.exit_code == ExitCode.OK, forced.output
    assert worktree_admin_dirs(project) == []


@pytest.mark.usefixtures("pr_gh")
def test_remove_takes_a_pull_request_whose_submodule_commit_is_on_no_branch(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """A submodule commit fetched by its id is in main/'s copy, so nothing is lost."""
    third = publish_pull_request(submodule.origin, 1, {"lib.txt": "three\n"})
    git(submodule.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    bump_pull_request(origin, 8, third, SAME_REPO_HEAD)
    add(runner, "--remote", "8")
    lib = project.worktree_path(SAME_REPO_PR_BRANCH) / SUBMODULE
    assert head_of(lib) == third
    fetched = f"refs/git-wt/fetched/{third}"
    assert git(project.main / SUBMODULE, "rev-parse", fetched).strip() == third
    result = runner.invoke(cli, ["remove", "pr-8"])
    assert result.exit_code == ExitCode.OK, result.output
    assert worktree_admin_dirs(project) == []


@pytest.mark.usefixtures("submodule")
def test_a_landed_branch_does_not_vouch_for_submodule_commits(
    project: Project,
    runner: CliRunner,
) -> None:
    """Without --force, submodule commits on no remote stop even a merged removal.

    ``remove --merged`` drops the branch checks, as its pull request landed.
    """
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    commit_files(path / SUBMODULE, {"mine.txt": "mine\n"})
    git(path, "commit", "-q", "-am", "bump lib")
    wt = worktree.worktree_at_path(project, path)
    assert wt is not None
    removal = RemovalOptions(branch_merged=True)
    with pytest.raises(GitWtError, match="has commits that are on no remote"):
        worktree.remove(project, load_project_config(project), wt, removal)
    assert path.is_dir()


def pull(runner: CliRunner, *args: str) -> Result:
    """Run ``git-wt pull <args> pr-7``."""
    return runner.invoke(cli, ["pull", *args, "pr-7"])


@pytest.mark.usefixtures("pr_gh")
@pytest.mark.parametrize("recurse", ["true", "false"])
def test_pull_moves_the_submodule_to_the_pull_requests_new_commit(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
    recurse: str,
) -> None:
    """The submodule follows the PR on its branch, whatever submodule.recurse says.

    The worktree stays clean, so it can be removed.
    """
    git(project.main, "config", "submodule.recurse", recurse)
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    bump_pull_request(origin, 7, submodule.second)
    result = pull(runner)
    assert result.exit_code == ExitCode.OK, result.output
    lib = project.worktree_path(FORK_PR_BRANCH) / SUBMODULE
    assert head_of(lib) == submodule.second
    assert branch_of(lib) == FORK_PR_BRANCH
    assert (
        f"Moved submodule {SUBMODULE} to {short_sha(submodule.second)}" in result.output
    )
    assert (
        git(project.main / SUBMODULE, "cat-file", "-t", submodule.second).strip()
        == "commit"
    )
    removed = runner.invoke(cli, ["remove", "pr-7"])
    assert removed.exit_code == ExitCode.OK, removed.output


@pytest.mark.usefixtures("pr_gh")
def test_pull_refuses_submodule_commits_on_no_remote_unless_forced(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """A submodule commit on no remote stops pull; --force moves past it."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    lib = project.worktree_path(FORK_PR_BRANCH) / SUBMODULE
    commit_on_side_branch(lib)
    bump_pull_request(origin, 7, submodule.second)
    result = pull(runner)
    assert result.exit_code != ExitCode.OK
    assert "has commits that are on no remote" in result.output
    assert head_of(lib) == submodule.first
    forced = pull(runner, "--force")
    assert forced.exit_code == ExitCode.OK, forced.output
    assert head_of(lib) == submodule.second
    assert branch_of(lib) == FORK_PR_BRANCH


@pytest.mark.usefixtures("pr_gh")
def test_pull_leaves_a_submodule_whose_commit_it_cannot_fetch(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """A commit neither main/'s copy nor its remote has leaves the submodule as is."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    lib = project.worktree_path(FORK_PR_BRANCH) / SUBMODULE
    bump_pull_request(origin, 7, "1" * len(submodule.first))
    result = pull(runner)
    assert result.exit_code == ExitCode.OK, result.output
    assert f"left submodule {SUBMODULE} as it was" in result.output
    assert head_of(lib) == submodule.first


@pytest.mark.usefixtures("pr_gh")
def test_pull_force_resets_a_worktree_whose_gitmodules_git_cannot_read(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """Conflict markers in .gitmodules don't stop pull --force."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    gitmodules = project.worktree_path(FORK_PR_BRANCH) / ".gitmodules"
    gitmodules.write_text('<<<<<<< HEAD\n[submodule "lib"\n')
    result = pull(runner, "--force")
    assert result.exit_code == ExitCode.OK, result.output
    assert "<<<<<<<" not in gitmodules.read_text()


@pytest.mark.usefixtures("pr_gh")
def test_pull_force_deletes_a_dropped_submodule_when_gitmodules_is_unreadable(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """Conflict markers in .gitmodules still let pull --force drop a submodule."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    path = project.worktree_path(FORK_PR_BRANCH)
    (path / ".gitmodules").write_text('<<<<<<< HEAD\n[submodule "lib"\n')
    files = {"drop.txt": "drop\n", SUBMODULE: None, ".gitmodules": None}
    publish_pull_request(origin, 7, files)
    result = pull(runner, "--force")
    assert result.exit_code == ExitCode.OK, result.output
    assert not (path / SUBMODULE).exists()
    assert f"removed submodule {SUBMODULE}" in result.output
    assert git(path, "status", "--porcelain") == ""


@pytest.mark.usefixtures("pr_gh")
def test_pull_deletes_a_submodule_the_pull_request_drops(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """The dropped submodule's directory goes; the worktree is clean after."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    files = {"drop.txt": "drop\n", SUBMODULE: None, ".gitmodules": None}
    publish_pull_request(origin, 7, files)
    result = pull(runner)
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path(FORK_PR_BRANCH)
    assert not (path / SUBMODULE).exists()
    assert f"removed submodule {SUBMODULE}" in result.output
    assert git(path, "status", "--porcelain") == ""


@pytest.mark.usefixtures("pr_gh")
def test_pull_keeps_files_the_pull_request_puts_where_its_submodule_was(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """A submodule the PR turns into plain files gives way to those files."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    vendored = f"{SUBMODULE}/vendored.txt"
    files = {SUBMODULE: None, ".gitmodules": None, vendored: "vendored\n"}
    publish_pull_request(origin, 7, files)
    result = pull(runner)
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path(FORK_PR_BRANCH)
    assert (path / vendored).read_text() == "vendored\n"
    assert not (path / SUBMODULE / ".git").exists()
    assert git(path, "status", "--porcelain") == ""


@pytest.mark.usefixtures("pr_gh")
def test_pull_leaves_a_repository_gitmodules_lists_but_the_index_lacks(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """A clone at a path .gitmodules names, with no submodule there, is kept."""
    stale = '[submodule "tools"]\n\tpath = tools\n\turl = /nowhere\n'
    gitmodules = (project.main / ".gitmodules").read_text() + stale
    ignore = {".gitignore": "tools/\n"}
    publish_pull_request(origin, 7, {".gitmodules": gitmodules, **ignore})
    add(runner, "--remote", "7")
    path = project.worktree_path(FORK_PR_BRANCH)
    git(path, "clone", "-q", str(submodule.origin), "tools")
    publish_pull_request(origin, 7, {"later.txt": "later\n", **ignore})
    result = pull(runner)
    assert result.exit_code == ExitCode.OK, result.output
    assert (path / "tools" / ".git").exists()


@pytest.mark.usefixtures("pr_gh")
def test_pull_force_discards_changes_in_an_unmoved_submodule(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """--force restores the submodule's tracked files though its commit stays."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    lib = project.worktree_path(FORK_PR_BRANCH) / SUBMODULE
    write_files(lib, {"lib.txt": "edited\n"})
    assert pull(runner).exit_code != ExitCode.OK
    forced = pull(runner, "--force")
    assert forced.exit_code == ExitCode.OK, forced.output
    assert (lib / "lib.txt").read_text() == "one\n"
    assert branch_of(lib) == FORK_PR_BRANCH


@pytest.mark.usefixtures("pr_gh")
def test_pull_leaves_a_submodule_whose_repository_git_kept_alone(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """A submodule emptied by hand stays empty; its repository keeps its branches."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    path = project.worktree_path(FORK_PR_BRANCH)
    lib = path / SUBMODULE
    commit_on_side_branch(lib)
    relative_git_dir = git(path, "rev-parse", "--git-path", f"modules/{SUBMODULE}")
    submodule_git_dir = path / relative_git_dir.strip()
    empty_out(lib)
    result = pull(runner)
    assert result.exit_code == ExitCode.OK, result.output
    assert "git still has its repository from an earlier checkout" in result.output
    assert list(lib.iterdir()) == []
    branches = git(
        path,
        f"--git-dir={submodule_git_dir}",
        "for-each-ref",
        "refs/heads/",
    )
    assert "refs/heads/side" in branches


@pytest.mark.usefixtures("submodule")
def test_remove_refuses_submodule_commits_main_s_copy_only_has_unreachable(
    project: Project,
    runner: CliRunner,
) -> None:
    """A commit that main/'s copy has on no branch, tag, or other ref counts as lost."""
    add(runner, TOPIC)
    lib = project.worktree_path(TOPIC) / SUBMODULE
    commit_on_side_branch(lib)
    git(project.main / SUBMODULE, "fetch", "-q", str(lib), "side")
    result = runner.invoke(cli, ["remove", TOPIC])
    assert result.exit_code != ExitCode.OK
    assert "has commits that are on no remote" in result.output


def test_add_does_not_expand_glob_submodule_paths(
    project: Project,
    runner: CliRunner,
    origin: Path,
    tmp_path: Path,
) -> None:
    """A submodule path with glob characters never clones other active submodules."""
    good = tmp_path / "good.git"
    evil = tmp_path / "evil.git"
    for bare, fname in ((good, "good.txt"), (evil, "evil.txt")):
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
        push_files(bare, {fname: "ok\n"}, branch="main")
    good_sha = git(good, "rev-parse", "refs/heads/main").strip()
    evil_sha = git(evil, "rev-parse", "refs/heads/main").strip()
    gitmodules = (
        f'[submodule "good"]\n\tpath = lib*\n\turl = {good}\n'
        f'[submodule "evil"]\n\tpath = lib2\n\turl = {evil}\n'
    )
    push_files(
        origin,
        {".gitmodules": gitmodules},
        submodule_path_to_commit={"lib*": good_sha, "lib2": evil_sha},
    )
    git(project.main, "pull", "-q", "--ff-only")
    git(project.main, "config", "submodule.active", ".")
    git(
        project.main,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
        "-q",
        "--",
        ":(literal)lib*",
    )
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    assert (path / "lib*" / ".git").exists()
    assert not (path / "lib2" / ".git").exists()


def test_add_clones_submodule_whose_name_contains_equals(
    project: Project,
    runner: CliRunner,
    origin: Path,
    tmp_path: Path,
) -> None:
    """A submodule name containing '=' still clones from main/'s local copy."""
    sub_origin = tmp_path / "eq.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(sub_origin))
    push_files(sub_origin, {"eq.txt": "ok\n"}, branch="main")
    sha = git(sub_origin, "rev-parse", "refs/heads/main").strip()
    gitmodules = f'[submodule "lib=v2"]\n\tpath = vendor/lib\n\turl = {sub_origin}\n'
    push_files(
        origin,
        {".gitmodules": gitmodules},
        submodule_path_to_commit={"vendor/lib": sha},
    )
    git(project.main, "pull", "-q", "--ff-only")
    git(
        project.main,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
        "-q",
    )
    # Remove remote repo so cloning must come from main/'s local copy.
    shutil.rmtree(sub_origin)
    add(runner, TOPIC)
    clone = project.worktree_path(TOPIC) / "vendor" / "lib"
    assert head_of(clone) == sha
    assert branch_of(clone) == TOPIC


def test_add_and_remove_distinguish_submodule_name_from_path(
    project: Project,
    runner: CliRunner,
    origin: Path,
    tmp_path: Path,
) -> None:
    """Cloning and kept-repository checks use .gitmodules name, not working path."""
    sub_origin = tmp_path / "named.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(sub_origin))
    push_files(sub_origin, {"v.txt": "ok\n"}, branch="main")
    sha = git(sub_origin, "rev-parse", "refs/heads/main").strip()
    gitmodules = f'[submodule "core"]\n\tpath = vendor/lib\n\turl = {sub_origin}\n'
    push_files(
        origin,
        {".gitmodules": gitmodules},
        submodule_path_to_commit={"vendor/lib": sha},
    )
    git(project.main, "pull", "-q", "--ff-only")
    git(
        project.main,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "update",
        "--init",
        "-q",
    )
    # Remove remote repo so cloning must come from main/'s local copy via name.
    shutil.rmtree(sub_origin)
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    sub_dir = path / "vendor" / "lib"
    assert head_of(sub_dir) == sha
    commit_on_side_branch(sub_dir)
    modules_core = path / git(path, "rev-parse", "--git-path", "modules/core").strip()
    empty_out(sub_dir)
    refused = runner.invoke(cli, ["remove", TOPIC])
    assert refused.exit_code != ExitCode.OK
    assert "submodule core" in refused.output
    assert "has commits that are on no remote" in refused.output
    # Anchoring the side branch in main/vendor/lib lets remove match by name.
    git(
        project.main / "vendor" / "lib",
        "fetch",
        "-q",
        str(modules_core),
        "refs/heads/side:refs/heads/kept",
    )
    removed = runner.invoke(cli, ["remove", TOPIC])
    assert removed.exit_code == ExitCode.OK, removed.output


def test_add_fetches_commit_main_copy_only_has_unreachable(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
    tmp_path: Path,
) -> None:
    """Dangling branch and non-branch commits in main/ are anchored on a ref."""
    main_lib = project.main / SUBMODULE
    git(main_lib, "fetch", "-q", str(submodule.origin), submodule.second)
    push_files(
        origin,
        {"bump.txt": "2\n"},
        branch="feat/dangling",
        submodule_path_to_commit={SUBMODULE: submodule.second},
    )
    add(runner, "--remote", "feat/dangling")
    removed = runner.invoke(cli, ["remove", "feat/dangling"])
    assert removed.exit_code == ExitCode.OK, removed.output

    # A non-branch PR commit already dangling in main/lib must be anchored under
    # FETCHED_REFS after plain `git fetch` does not create a tracking ref for it.
    git(submodule.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    scratch = tmp_path / "dangling-pr-sub"
    git(tmp_path, "clone", "-q", str(submodule.origin), str(scratch))
    commit_files(scratch, {"pr.txt": "pr\n"})
    pr_only = head_of(scratch)
    git(scratch, "push", "-q", "origin", "HEAD:refs/pull/55/head")
    git(main_lib, "fetch", "-q", str(submodule.origin), pr_only)
    push_files(
        origin,
        {"bump_pr.txt": "3\n"},
        branch="feat/dangling-pr",
        submodule_path_to_commit={SUBMODULE: pr_only},
    )
    add(runner, "--remote", "feat/dangling-pr")
    removed_pr = runner.invoke(cli, ["remove", "feat/dangling-pr"])
    assert removed_pr.exit_code == ExitCode.OK, removed_pr.output


@pytest.mark.usefixtures("submodule")
def test_remove_refuses_preserved_modules_dir_masked_by_standalone_clone(
    project: Project,
    runner: CliRunner,
    submodule: SubmoduleRepo,
) -> None:
    """Replacing a submodule checkout with a standalone clone still guards modules/."""
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    lib = path / SUBMODULE
    commit_on_side_branch(lib)
    shutil.rmtree(lib)
    git(path, "clone", "-q", str(submodule.origin), SUBMODULE)
    git(lib, "checkout", "-q", submodule.first)
    result = runner.invoke(cli, ["remove", TOPIC])
    assert result.exit_code != ExitCode.OK
    assert "has commits that are on no remote" in result.output


def test_remove_refuses_nested_submodule_and_submodule_absent_from_main(
    project: Project,
    runner: CliRunner,
    submodule: SubmoduleRepo,
    tmp_path: Path,
) -> None:
    """Unpushed commits in nested or main-absent submodules block remove."""
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    lib = path / SUBMODULE
    inner_origin = tmp_path / "inner.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(inner_origin))
    push_files(inner_origin, {"i.txt": "1\n"}, branch="main")
    git(
        lib,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(inner_origin),
        "inner",
    )
    git(lib, "commit", "-q", "-m", "add inner")
    git(lib, "push", "-q", "origin", f"HEAD:refs/heads/{TOPIC}")
    git(lib, "fetch", "-q", "origin")
    commit_on_side_branch(lib / "inner")
    nested_refused = runner.invoke(cli, ["remove", TOPIC])
    assert nested_refused.exit_code != ExitCode.OK
    assert "has commits that are on no remote" in nested_refused.output
    assert runner.invoke(cli, ["remove", TOPIC, "--force"]).exit_code == ExitCode.OK

    # Deinitialize main/lib and commit on a side branch in a fresh worktree.
    add(runner, "feat/no-main")
    wt2 = project.worktree_path("feat/no-main")
    git(project.main, "submodule", "deinit", "-q", "--force", SUBMODULE)
    commit_on_side_branch(wt2 / SUBMODULE)
    no_main_refused = runner.invoke(cli, ["remove", "feat/no-main"])
    assert no_main_refused.exit_code != ExitCode.OK
    assert "has commits that are on no remote" in no_main_refused.output
    assert submodule.first  # keeps fixture reference clear


@pytest.mark.usefixtures("pr_gh")
def test_remove_merged_cli_refuses_unpushed_submodule_commits(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """CLI ``remove --merged --yes`` still protects unpushed submodule commits."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    path = project.worktree_path(FORK_PR_BRANCH)
    commit_on_side_branch(path / SUBMODULE)
    env = {"FAKE_GH_STATE": "MERGED"}
    refused = runner.invoke(cli, ["remove", "--merged", "--yes"], env=env)
    assert refused.exit_code == ExitCode.FAILURE
    assert "has commits that are on no remote" in refused.output
    assert path.is_dir()
    forced = runner.invoke(cli, ["remove", "--merged", "--yes", "--force"], env=env)
    assert forced.exit_code == ExitCode.OK, forced.output
    assert not path.exists()


@pytest.mark.usefixtures("submodule")
def test_remove_refuses_moved_dirty_and_staged_submodule(
    project: Project,
    runner: CliRunner,
    submodule: SubmoduleRepo,
) -> None:
    """A moved submodule with dirty files or a staged gitlink still blocks remove."""
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    lib = path / SUBMODULE
    git(lib, "fetch", "-q", "origin")
    git(lib, "switch", "-q", "-d", submodule.second)
    write_files(lib, {"lib.txt": "dirty\n"})
    dirty = runner.invoke(cli, ["remove", TOPIC])
    assert dirty.exit_code == ExitCode.GIT
    assert "has local changes" in dirty.output

    git(lib, "checkout", "-q", "--", "lib.txt")
    git(path, "add", SUBMODULE)
    git(lib, "switch", "-q", "-d", submodule.first)
    staged = runner.invoke(cli, ["remove", TOPIC])
    assert staged.exit_code == ExitCode.GIT
    assert "has local changes" in staged.output


@pytest.mark.usefixtures("pr_gh")
def test_pull_clones_newly_added_submodule_and_warns_when_unfetchable(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """Pull clones an added submodule and warns if its commit cannot be fetched."""
    publish_pull_request(
        origin,
        7,
        {"plain.txt": "x\n", SUBMODULE: None, ".gitmodules": None},
    )
    add(runner, "--remote", "7")
    path = project.worktree_path(FORK_PR_BRANCH)
    assert not (path / SUBMODULE / ".git").exists()

    gitmodules = (project.main / ".gitmodules").read_text()
    publish_pull_request(
        origin,
        7,
        {".gitmodules": gitmodules},
        submodule_path_to_commit={SUBMODULE: "1" * len(submodule.first)},
    )
    missing = pull(runner)
    assert missing.exit_code == ExitCode.OK, missing.output
    assert f"left submodule {SUBMODULE} empty" in missing.output
    assert not (path / SUBMODULE / ".git").exists()

    publish_pull_request(
        origin,
        7,
        {".gitmodules": gitmodules},
        submodule_path_to_commit={SUBMODULE: submodule.second},
    )
    added = pull(runner)
    assert added.exit_code == ExitCode.OK, added.output
    assert f"Checked out submodule {SUBMODULE}" in added.output
    assert head_of(path / SUBMODULE) == submodule.second
    assert branch_of(path / SUBMODULE) == FORK_PR_BRANCH


@pytest.mark.usefixtures("pr_gh")
def test_pull_without_main_copy_keeps_fetched_pr_commit_removable(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
    tmp_path: Path,
) -> None:
    """A non-branch PR submodule commit fetched without main/'s copy is not unpushed."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    git(project.main, "submodule", "deinit", "-q", "--force", SUBMODULE)
    git(submodule.origin, "config", "uploadpack.allowAnySHA1InWant", "true")
    scratch = tmp_path / "pr-sub"
    git(tmp_path, "clone", "-q", str(submodule.origin), str(scratch))
    commit_files(scratch, {"pr_only.txt": "pr\n"})
    pr_only = head_of(scratch)
    git(scratch, "push", "-q", "origin", "HEAD:refs/pull/99/head")
    bump_pull_request(origin, 7, pr_only)

    pulled = pull(runner)
    assert pulled.exit_code == ExitCode.OK, pulled.output
    lib = project.worktree_path(FORK_PR_BRANCH) / SUBMODULE
    assert head_of(lib) == pr_only
    assert pull(runner).exit_code == ExitCode.OK
    removed = runner.invoke(cli, ["remove", "pr-7"])
    assert removed.exit_code == ExitCode.OK, removed.output


@pytest.mark.usefixtures("pr_gh")
def test_pull_force_resets_submodule_with_unborn_head(
    project: Project,
    runner: CliRunner,
    origin: Path,
    submodule: SubmoduleRepo,
) -> None:
    """An unborn HEAD inside a submodule does not stop remove or pull --force."""
    bump_pull_request(origin, 7, submodule.first)
    add(runner, "--remote", "7")
    lib = project.worktree_path(FORK_PR_BRANCH) / SUBMODULE
    git(lib, "switch", "-q", "--orphan", "scratch")
    forced = pull(runner, "--force")
    assert forced.exit_code == ExitCode.OK, forced.output
    assert head_of(lib) == submodule.first
    assert branch_of(lib) == FORK_PR_BRANCH

    git(lib, "switch", "-q", "--orphan", "scratch2")
    removed = runner.invoke(cli, ["remove", "pr-7"])
    assert removed.exit_code == ExitCode.OK, removed.output


@pytest.mark.usefixtures("submodule")
def test_sync_leaves_symlinked_dropped_submodule_alone(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """Dropping a submodule refuses direct symlinks and symlinked parent escapes."""
    add(runner, TOPIC)
    path = project.worktree_path(TOPIC)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".git").write_text("sentinel\n")
    (outside / "keep.txt").write_text("safe\n")
    shutil.rmtree(path / SUBMODULE)
    (path / SUBMODULE).symlink_to(outside)
    git(path, "rm", "-q", "--cached", SUBMODULE)
    submodules.sync(project, path, TOPIC, [SUBMODULE], force=True)
    assert (path / SUBMODULE).is_symlink()
    assert (outside / "keep.txt").read_text() == "safe\n"

    # A symlinked parent directory means target.is_symlink() is False, so the
    # resolved containment check must protect outside/nested from rmtree.
    nested_outside = tmp_path / "outside-parent"
    (nested_outside / "nested").mkdir(parents=True)
    (nested_outside / "nested" / ".git").write_text("sentinel\n")
    (nested_outside / "nested" / "keep.txt").write_text("safe\n")
    (path / "vendor").symlink_to(nested_outside)
    submodules.sync(project, path, TOPIC, ["vendor/nested"], force=True)
    assert (nested_outside / "nested" / "keep.txt").read_text() == "safe\n"
