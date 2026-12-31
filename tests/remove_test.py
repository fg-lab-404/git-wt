# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt remove`` in both its single and ``--merged`` forms."""

import json
import shutil
import time
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from git_wt import console, task, worktree
from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.external_clis.git import branch_config_key
from git_wt.project import Project
from tests.conftest import (
    FORK_PR_BRANCH,
    GH_FORBIDDEN,
    GH_NOT_ON_GITHUB,
    GLAB_NOT_ON_GITLAB,
    commit_files,
    git,
    git_config,
    local_branches,
    make_agent_worktree,
    make_config,
    make_provider_config,
    make_task,
    make_task_member,
    make_worktree,
    same_path,
    write_config,
    write_script,
)

SLOW_GH_SECONDS = 5

FAKE_GH = """case "$1 $2" in
    "repo view")
        echo '{"nameWithOwner": "o/r", "url": "https://github.com/o/r"}'
        ;;
    "api graphql")
        [ -n "${FAKE_GH_LOGGED_OUT:-}" ] && exit 4
        printf '{"data": {"repository": {'
        sep=""
        while [ $# -gt 0 ]; do
            case "$1=$2" in
                -f=b[0-9]*=*)
                    alias="${2%%=*}"
                    branch="${2#*=}"
                    printf '%s"%s": {"nodes": [' "$sep" "$alias"
                    if [ "$branch" = "u/test/merged" ]; then
                        oid="${FAKE_GH_OID:-$(git rev-parse "refs/heads/$branch")}"
                        printf '{"number": 42, "headRefOid": "%s", ' "$oid"
                        printf '"commits": {"nodes": ['
                        csep=""
                        for commit in ${FAKE_GH_COMMITS:-$oid}; do
                            printf '%s{"commit": {"oid": "%s"}}' "$csep" "$commit"
                            csep=","
                        done
                        printf ']}}'
                    fi
                    printf ']}'
                    sep=","
                    ;;
            esac
            shift
        done
        printf '}}}'
        ;;
    *) echo "unexpected gh call: $*" >&2; exit 1 ;;
esac
"""

pytestmark = pytest.mark.usefixtures("in_main")


def test_remove_keeps_a_task_branch_checked_out_outside_a_task_folder(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch git-wt made for a task, checked out elsewhere later, is kept."""
    member = make_task_member(make_task(tmp_path / "fix-login"), project, "u/test/x")
    git(project.main, "worktree", "remove", str(member))
    scratch = tmp_path / "scratch"
    git(project.main, "worktree", "add", "-q", str(scratch), "u/test/x")
    monkeypatch.chdir(scratch)
    result = runner.invoke(cli, ["remove", "--force"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "u/test/x" in local_branches(project)


def test_remove_a_worktree_of_a_deleted_task_names_its_branch(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """The fix for a task folder deleted by hand also deletes the branch it made."""
    folder = make_task(tmp_path / "gone")
    make_task_member(folder, project, "u/test/gone")
    shutil.rmtree(folder)
    result = runner.invoke(cli, ["remove", "gone"])
    assert result.exit_code != ExitCode.OK
    assert "branch -D u/test/gone" in result.output


@pytest.fixture
def fake_gh(bin_dir: Path) -> None:
    """Put a scripted ``gh`` first on PATH."""
    write_script(bin_dir / "gh", FAKE_GH)


def test_remove_single(project: Project, runner: CliRunner) -> None:
    """The worktree directory, its empty parents, and its branch all go away."""
    make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not project.worktree_path("u/test/feat").exists()
    assert not (project.worktrees_dir / "u").exists()
    assert project.worktrees_dir.is_dir()
    assert "u/test/feat" not in local_branches(project)
    assert "Removed" in result.output


def test_remove_unknown_name(runner: CliRunner) -> None:
    """A name with no worktree is a clear error."""
    result = runner.invoke(cli, ["remove", "nope"])
    assert result.exit_code == ExitCode.FAILURE
    assert "no worktree for branch 'u/test/nope'" in result.output


def test_remove_dirty_needs_force(project: Project, runner: CliRunner) -> None:
    """Local changes stop removal before pre_remove runs; --force overrides them."""
    write_config(project, make_config(pre_remove=['touch "$GIT_WT_MAIN/ran"']))
    path = make_worktree(project, "u/test/feat")
    (path / "scratch.txt").write_text("x")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.GIT
    assert "--force" in result.output
    assert not (project.main / "ran").exists()
    assert path.exists()
    result = runner.invoke(cli, ["remove", "feat", "--force"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not path.exists()


def test_remove_refuses_files_a_pre_remove_hook_writes(
    project: Project,
    runner: CliRunner,
) -> None:
    """A file a pre_remove hook writes into the worktree stops removal."""
    write_config(project, make_config(pre_remove=["echo late > late.txt"]))
    path = make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.GIT
    assert "has local changes" in result.output
    assert (path / "late.txt").exists()


def test_remove_runs_pre_remove_and_continues_on_failure(
    project: Project,
    runner: CliRunner,
) -> None:
    """pre_remove hooks run in the worktree; a failure is reported, not blocking."""
    hook = 'printf "%s" "$GIT_WT_HOOK" > "$GIT_WT_MAIN/hook.out"'
    write_config(project, make_config(pre_remove=[hook, "false"]))
    make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (project.main / "hook.out").read_text() == "pre_remove"
    assert "pre_remove hook [2/2] exited 1" in result.output
    assert "removal continues" in result.output
    assert not project.worktree_path("u/test/feat").exists()


def test_remove_no_hooks(project: Project, runner: CliRunner) -> None:
    """``--no-hooks`` skips pre_remove."""
    write_config(project, make_config(pre_remove=["false"]))
    make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["remove", "feat", "--no-hooks"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "pre_remove" not in result.output


def test_remove_from_inside_worktree(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing the worktree you are in works and tells you to cd out."""
    path = make_worktree(project, "u/test/feat")
    monkeypatch.chdir(path)
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "your shell is still inside the removed worktree" in result.output
    assert not path.exists()


def test_remove_without_name_removes_the_current_worktree(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    cd_file: Path,
) -> None:
    """With no name, the worktree holding the working directory goes; others stay."""
    path = make_worktree(project, "u/test/feat")
    other = make_worktree(project, "u/test/other")
    (path / "sub").mkdir()
    monkeypatch.chdir(path / "sub")
    result = runner.invoke(cli, ["remove"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not path.exists()
    assert "u/test/feat" not in local_branches(project)
    assert other.is_dir()
    assert same_path(cd_file.read_text(), project.main)


def test_remove_without_name_picks_the_innermost_worktree(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Inside an agent worktree nested in another, only the nested one goes."""
    outer = make_worktree(project, "u/test/feat")
    inner = make_agent_worktree(project, outer)
    monkeypatch.chdir(inner)
    result = runner.invoke(cli, ["remove"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not inner.exists()
    assert outer.is_dir()
    assert "u/test/feat" in local_branches(project)


@pytest.mark.parametrize("where", ["main", "root"])
def test_remove_without_name_outside_a_worktree(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    where: str,
) -> None:
    """From main/ or the project root, a missing name is a usage error."""
    path = make_worktree(project, "u/test/feat")
    monkeypatch.chdir(getattr(project, where))
    result = runner.invoke(cli, ["remove"])
    assert result.exit_code == ExitCode.USAGE
    assert "not inside a worktree; pass <name> or --merged" in result.output
    assert path.is_dir()


@pytest.mark.parametrize(
    "args",
    [["feat", "--merged"], ["feat", "--yes"], ["feat", "--dry-run"]],
)
def test_remove_usage_errors(runner: CliRunner, args: list[str]) -> None:
    """<name> with --merged, and the --merged-only flags without it, are rejected."""
    assert runner.invoke(cli, ["remove", *args]).exit_code == ExitCode.USAGE


@pytest.mark.usefixtures("fake_gh")
def test_remove_merged_dry_run(project: Project, runner: CliRunner) -> None:
    """--dry-run lists worktrees with a merged PR and changes nothing."""
    make_worktree(project, "u/test/merged")
    make_worktree(project, "u/test/open")
    result = runner.invoke(cli, ["remove", "--merged", "--dry-run"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "u/test/merged  (#42)" in result.output
    assert "u/test/open" not in result.output
    assert project.worktree_path("u/test/merged").exists()


@pytest.mark.usefixtures("fake_gh")
def test_remove_merged_warns_unknown_config_key_once(
    project: Project,
    runner: CliRunner,
) -> None:
    """Unknown config keys warn once in both --dry-run and actual removal."""
    write_config(project, f'{make_config()}\n[provider]\ntipe = "github"\n')
    make_worktree(project, "u/test/merged")
    dry = runner.invoke(cli, ["remove", "--merged", "--dry-run"])
    assert dry.exit_code == ExitCode.OK, dry.output
    assert dry.stderr.count("unknown key 'provider.tipe'") == 1
    removed = runner.invoke(cli, ["remove", "--merged", "--yes"])
    assert removed.exit_code == ExitCode.OK, removed.output
    assert removed.stderr.count("unknown key 'provider.tipe'") == 1


@pytest.mark.usefixtures("fake_gh")
def test_remove_merged_yes(project: Project, runner: CliRunner) -> None:
    """--yes removes the merged worktrees without prompting and keeps the rest."""
    make_worktree(project, "u/test/merged")
    make_worktree(project, "u/test/open")
    result = runner.invoke(cli, ["remove", "--merged", "--yes"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not project.worktree_path("u/test/merged").exists()
    assert project.worktree_path("u/test/open").exists()
    assert local_branches(project) == {"main", "u/test/open"}


@pytest.mark.usefixtures("fake_gh")
def test_remove_merged_prompt_declined(project: Project, runner: CliRunner) -> None:
    """Answering no at the prompt removes nothing."""
    make_worktree(project, "u/test/merged")
    result = runner.invoke(cli, ["remove", "--merged"], input="n\n")
    assert result.exit_code == ExitCode.OK, result.output
    assert "Cancelled." in result.output
    assert project.worktree_path("u/test/merged").exists()


@pytest.mark.usefixtures("fake_gh")
def test_remove_merged_nothing_to_do(project: Project, runner: CliRunner) -> None:
    """No merged PRs is not an error."""
    make_worktree(project, "u/test/open")
    result = runner.invoke(cli, ["remove", "--merged", "--yes"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "No worktrees with a merged pull request." in result.output


@pytest.mark.usefixtures("gh_missing")
def test_remove_merged_without_gh(project: Project, runner: CliRunner) -> None:
    """A missing gh is reported before anything else happens."""
    write_config(project, make_provider_config("github"))
    make_worktree(project, "u/test/merged")
    result = runner.invoke(cli, ["remove", "--merged"])
    assert result.exit_code == ExitCode.FAILURE
    assert "gh is not installed" in result.output


@pytest.mark.usefixtures("fake_gh")
def test_remove_merged_unauthenticated(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unauthenticated gh is reported with the fix."""
    make_worktree(project, "u/test/merged")
    monkeypatch.setenv("FAKE_GH_LOGGED_OUT", "1")
    result = runner.invoke(cli, ["remove", "--merged"])
    assert result.exit_code == ExitCode.FAILURE
    assert "gh auth login" in result.output


def test_hand_deleted_worktrees_stay_removable(
    project: Project,
    runner: CliRunner,
) -> None:
    """Adding, rolling back, or removing one worktree keeps the others' entries."""
    for name in ("one", "two", "three"):
        shutil.rmtree(make_worktree(project, f"u/test/{name}"))
    write_config(project, make_config(post_create=["false"]))
    assert runner.invoke(cli, ["add", "four"]).exit_code == ExitCode.FAILURE
    assert runner.invoke(cli, ["add", "one", "--no-hooks"]).exit_code == ExitCode.OK
    assert runner.invoke(cli, ["remove", "two"]).exit_code == ExitCode.OK
    assert runner.invoke(cli, ["remove", "three"]).exit_code == ExitCode.OK
    assert local_branches(project) == {"main", "u/test/one"}


def test_remove_from_inside_requests_cd(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    cd_file: Path,
) -> None:
    """With the shell integration, the shell moves to main/ and no note is printed."""
    path = make_worktree(project, "u/test/feat")
    monkeypatch.chdir(path)
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), project.main)
    assert "still inside" not in result.output


def test_remove_from_main_requests_no_cd(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
) -> None:
    """A shell outside the removed worktree stays where it is."""
    make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert cd_file.read_text() == ""


def test_failed_remove_keeps_the_shell_inside(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    cd_file: Path,
) -> None:
    """A worktree git refuses to remove keeps the shell, without the note."""
    path = make_worktree(project, "u/test/feat")
    (path / "scratch.txt").write_text("x")
    monkeypatch.chdir(path)
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.GIT
    assert cd_file.read_text() == ""
    assert "still inside" not in result.output
    assert path.exists()


@pytest.mark.usefixtures("providers_missing")
def test_remove_refuses_unpushed_commits(project: Project, runner: CliRunner) -> None:
    """A branch with commits on no remote keeps its worktree until --force.

    Without gh there is no merged pull request check, and no warning about it.
    """
    path = make_worktree(project, "u/test/feat")
    commit_files(path, {"work.txt": "work\n"})
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "commits that are on no remote" in result.output
    assert console.WARNING not in result.output
    assert path.exists()
    assert "u/test/feat" in local_branches(project)
    result = runner.invoke(cli, ["remove", "feat", "--force"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "u/test/feat" not in local_branches(project)


def test_remove_keeps_a_branch_switched_to_inside(
    project: Project,
    runner: CliRunner,
) -> None:
    """Only the worktree's own branch is deleted; another checked-out one is kept."""
    path = make_worktree(project, "u/test/feat")
    git(path, "switch", "-q", "-c", "experiment")
    commit_files(path, {"work.txt": "work\n"})
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "kept branch 'experiment'" in result.output
    assert local_branches(project) == {"main", "experiment"}


def test_remove_keeps_its_branch_checked_out_elsewhere(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """The path's branch, checked out in another worktree, is kept."""
    path = make_worktree(project, "u/test/feat")
    git(path, "switch", "-q", "-c", "experiment")
    git(project.main, "worktree", "add", "-q", str(tmp_path / "other"), "u/test/feat")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not path.exists()
    assert {"u/test/feat", "experiment"} <= local_branches(project)


@pytest.mark.usefixtures("fake_gh")
@pytest.mark.parametrize(
    ("args", "exit_code", "reason"),
    [
        (["--merged", "--yes"], ExitCode.OK, "does not contain the branch's latest"),
        (["merged"], ExitCode.FAILURE, "commits that are on no remote"),
    ],
)
def test_merged_pr_missing_the_newest_commits_keeps_the_branch(
    project: Project,
    runner: CliRunner,
    args: list[str],
    exit_code: ExitCode,
    reason: str,
) -> None:
    """A merged PR that ends before the branch tip does not make it removable."""
    path = make_worktree(project, "u/test/merged")
    merged = git(project.main, "rev-parse", "u/test/merged").strip()
    commit_files(path, {"work.txt": "work\n"})
    result = runner.invoke(cli, ["remove", *args], env={"FAKE_GH_OID": merged})
    assert result.exit_code == exit_code, result.output
    assert reason in result.output
    assert path.exists()
    assert "u/test/merged" in local_branches(project)


@pytest.mark.usefixtures("fake_gh", "prompt_checks_lock")
def test_remove_merged_prompts_without_the_lock(
    project: Project,
    runner: CliRunner,
) -> None:
    """Other git-wt commands can run while --merged waits at its prompt."""
    make_worktree(project, "u/test/merged")
    result = runner.invoke(cli, ["remove", "--merged"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not project.worktree_path("u/test/merged").exists()


@pytest.mark.usefixtures("fake_gh")
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("commit", "moved past its merged pull request"),
        ("remove", "the worktree changed since listing"),
        ("edit", "has local changes"),
    ],
)
def test_remove_merged_reports_worktrees_changed_at_the_prompt(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
    reason: str,
) -> None:
    """A worktree that changes while the prompt waits is kept, and the run fails."""
    path = make_worktree(project, "u/test/merged")

    def confirm(*_args: object, **_kwargs: object) -> bool:
        if change == "commit":
            commit_files(path, {"work.txt": "work\n"})
        elif change == "remove":
            git(project.main, "worktree", "remove", str(path))
        else:
            (path / "scratch.txt").write_text("x")
        return True

    monkeypatch.setattr(click, "confirm", confirm)
    result = runner.invoke(cli, ["remove", "--merged"])
    assert result.exit_code == ExitCode.FAILURE
    assert reason in result.output
    assert "1 of 1 removal(s) failed: u/test/merged" in result.output
    assert "u/test/merged" in local_branches(project)


@pytest.mark.usefixtures("fake_gh")
def test_remove_merged_when_the_pr_moved_on(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch behind its merged PR (commits added on GitHub) is still removable."""
    path = make_worktree(project, "u/test/merged")
    tip = git(project.main, "rev-parse", "u/test/merged").strip()
    pr_head = "f" * 40
    monkeypatch.setenv("FAKE_GH_OID", pr_head)
    monkeypatch.setenv("FAKE_GH_COMMITS", f"{tip} {pr_head}")
    result = runner.invoke(cli, ["remove", "--merged", "--yes"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not path.exists()
    assert "u/test/merged" not in local_branches(project)


@pytest.mark.usefixtures("fake_gh")
def test_remove_name_accepts_commits_in_a_merged_pr(
    project: Project,
    runner: CliRunner,
) -> None:
    """Commits on no remote but in a merged PR (a squash merge) need no --force."""
    path = make_worktree(project, "u/test/merged")
    commit_files(path, {"work.txt": "work\n"})
    result = runner.invoke(cli, ["remove", "merged"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "is in merged pull request #42" in result.output
    assert not path.exists()
    assert "u/test/merged" not in local_branches(project)


def test_remove_warns_when_gh_cannot_check_merged_prs(
    project: Project,
    runner: CliRunner,
) -> None:
    """A failed merged-PR lookup is named before unpushed commits stop the removal."""
    path = make_worktree(project, "u/test/merged")
    commit_files(path, {"work.txt": "work\n"})
    result = runner.invoke(cli, ["remove", "merged"])
    assert result.exit_code == ExitCode.FAILURE
    assert (
        f"{console.WARNING} merged pull requests not checked for 'u/test/merged': "
        "gh is disabled in tests"
    ) in result.output
    assert "commits that are on no remote" in result.output
    assert path.exists()


def test_remove_is_quiet_when_no_remote_is_on_github(
    project: Project,
    runner: CliRunner,
    bin_dir: Path,
) -> None:
    """A repository hosted off any known provider has no merged PR/MR warning."""
    write_script(bin_dir / "gh", f"echo '{GH_NOT_ON_GITHUB}' >&2\nexit 1")
    write_script(bin_dir / "glab", f"echo '{GLAB_NOT_ON_GITLAB}' >&2\nexit 1")
    path = make_worktree(project, "u/test/feat")
    commit_files(path, {"work.txt": "work\n"})
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "commits that are on no remote" in result.output
    assert console.WARNING not in result.output


def test_remove_gives_up_on_a_slow_merged_pr_check(
    project: Project,
    runner: CliRunner,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A gh that does not answer in time is stopped, warned about, and not trusted."""
    write_script(bin_dir / "gh", f"exec sleep {SLOW_GH_SECONDS}")
    monkeypatch.setattr(worktree, "MERGED_PR_TIMEOUT", 0.3)
    path = make_worktree(project, "u/test/feat")
    commit_files(path, {"work.txt": "work\n"})
    started = time.monotonic()
    result = runner.invoke(cli, ["remove", "feat"])
    assert time.monotonic() - started < SLOW_GH_SECONDS
    assert result.exit_code == ExitCode.FAILURE
    assert (
        f"{console.WARNING} merged pull requests not checked for 'u/test/feat': "
        "gh did not answer within 0.3s"
    ) in result.output
    assert path.exists()


def test_remove_without_a_remote_skips_the_merged_pr_check(
    project: Project,
    runner: CliRunner,
) -> None:
    """Without a remote there is no merged pull request to look up, and no warning."""
    path = make_worktree(project, "u/test/feat")
    commit_files(path, {"work.txt": "work\n"})
    git(project.main, "remote", "remove", "origin")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "commits that are on no remote" in result.output
    assert console.WARNING not in result.output


def test_remove_counts_untracked_files_status_hides(
    project: Project,
    runner: CliRunner,
) -> None:
    """Untracked files are local changes even with status.showUntrackedFiles=no."""
    path = make_worktree(project, "u/test/feat")
    git(project.main, "config", "status.showUntrackedFiles", "no")
    (path / "notes.txt").write_text("x")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.GIT
    assert (path / "notes.txt").exists()


def test_remove_refuses_a_locked_worktree_before_pre_remove(
    project: Project,
    runner: CliRunner,
) -> None:
    """A locked worktree stays, even with --force, and pre_remove does not run."""
    write_config(project, make_config(pre_remove=['touch "$GIT_WT_MAIN/ran"']))
    path = make_worktree(project, "u/test/feat")
    git(project.main, "worktree", "lock", str(path))
    result = runner.invoke(cli, ["remove", "feat", "--force"])
    assert result.exit_code == ExitCode.GIT
    assert "git worktree unlock" in result.output
    assert not (project.main / "ran").exists()
    assert path.exists()


def test_remove_keeps_detached_commits_of_a_deleted_directory(
    project: Project,
    runner: CliRunner,
) -> None:
    """Detached commits block removal after the directory was deleted by hand."""
    path = project.worktree_path("u/test/feat")
    git(project.main, "worktree", "add", "-q", "--detach", str(path), "origin/main")
    commit_files(path, {"wip.txt": "wip"})
    shutil.rmtree(path)
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "detached commits" in result.output


def test_remove_checks_detached_commits_next_to_a_head_file(
    project: Project,
    runner: CliRunner,
) -> None:
    """A file named HEAD in a detached worktree does not break the commit check."""
    path = project.worktree_path("u/test/feat")
    git(project.main, "worktree", "add", "-q", "--detach", str(path), "origin/main")
    commit_files(path, {"HEAD": "x"})
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "detached commits" in result.output


def test_remove_keeps_the_working_directory(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing the last worktree under the working directory keeps that directory."""
    make_worktree(project, "u/test/feat")
    parent = project.worktrees_dir / "u" / "test"
    monkeypatch.chdir(parent)
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert parent.is_dir()


def test_remove_an_untouched_pull_request_checkout_offline(
    project: Project,
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
) -> None:
    """A fork PR's checkout needs no --force and no gh; its records go too."""
    result = runner.invoke(cli, ["remove", "pr-7"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not pr_worktrees[0].exists()
    assert FORK_PR_BRANCH not in local_branches(project)
    assert "pr/alice" not in git_config(project)


def test_remove_keeps_commits_made_on_a_pull_request(
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
) -> None:
    """Commits past the checkout that gh cannot vouch for need --force."""
    commit_files(pr_worktrees[0], {"more.txt": "more\n"})
    result = runner.invoke(cli, ["remove", "pr-7"])
    assert result.exit_code == ExitCode.FAILURE
    assert "commits that are not in pull request #7 or on any remote" in result.output
    assert pr_worktrees[0].exists()
    result = runner.invoke(cli, ["remove", "pr-7", "--force"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not pr_worktrees[0].exists()


def test_remove_warns_when_gh_cannot_answer_for_the_pull_request(
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
    bin_dir: Path,
) -> None:
    """An error on the pull request is named before its commits stop the removal."""
    error = {
        "type": "FORBIDDEN",
        "path": ["repository", "n0", "timelineItems"],
        "message": GH_FORBIDDEN,
    }
    response = {"data": {"repository": {"n0": None}}, "errors": [error]}
    write_script(
        bin_dir / "gh",
        f"""case "$1 $2" in
    "repo view") echo '{{"nameWithOwner": "o/r", "url": "https://github.com/o/r"}}' ;;
    *) echo '{json.dumps(response)}'; exit 1 ;;
esac""",
    )
    commit_files(pr_worktrees[0], {"more.txt": "more\n"})
    result = runner.invoke(cli, ["remove", "pr-7"])
    assert result.exit_code == ExitCode.FAILURE
    assert (
        f"{console.WARNING} pull requests not checked for '{FORK_PR_BRANCH}': "
        f"{GH_FORBIDDEN}"
    ) in result.output
    assert "commits that are not in pull request #7 or on any remote" in result.output
    assert pr_worktrees[0].exists()


@pytest.mark.usefixtures("pr_gh")
def test_remove_accepts_commits_the_pull_request_holds(
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Commits past the checkout pass once the pull request holds the tip."""
    commit_files(pr_worktrees[0], {"more.txt": "more\n"})
    tip = git(pr_worktrees[0], "rev-parse", "HEAD").strip()
    result = runner.invoke(cli, ["remove", "pr-7"])
    assert result.exit_code == ExitCode.FAILURE
    monkeypatch.setenv("FAKE_GH_COMMITS", tip)
    result = runner.invoke(cli, ["remove", "pr-7"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "is in pull request #7" in result.output
    assert not pr_worktrees[0].exists()


def test_remove_a_same_repo_pull_request_with_pushed_commits(
    project: Project,
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
) -> None:
    """Commits pushed to a same-repo PR's branch are on a remote; gh is not needed."""
    path = pr_worktrees[1]
    commit_files(path, {"more.txt": "more\n"})
    git(path, "push", "-q", "origin", "HEAD:gh/bob/8/head")
    git(project.main, "fetch", "-q", "origin")
    result = runner.invoke(cli, ["remove", "pr-8"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not path.exists()


@pytest.mark.usefixtures("pr_gh")
@pytest.mark.parametrize(("state", "closer"), [("MERGED", ""), ("CLOSED", "Commit")])
def test_remove_merged_takes_pull_requests_that_landed(
    project: Project,
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
    state: str,
    closer: str,
) -> None:
    """A PR worktree goes once its PR merged or a commit closed it."""
    make_worktree(project, "u/test/feat")
    env = {"FAKE_GH_STATE": state, "FAKE_GH_CLOSER": closer}
    result = runner.invoke(cli, ["remove", "--merged", "--yes"], env=env)
    assert result.exit_code == ExitCode.OK, result.output
    assert not pr_worktrees[0].exists()
    assert project.worktree_path("u/test/feat").exists()


@pytest.mark.usefixtures("pr_gh")
@pytest.mark.parametrize(
    ("state", "note"),
    [
        ("CLOSED", "pull request #7 was closed without landing; skipped"),
        ("OPEN", ""),
    ],
)
def test_remove_merged_keeps_pull_requests_that_did_not_land(
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
    state: str,
    note: str,
) -> None:
    """A PR closed by hand, or still open, keeps its worktree."""
    env = {"FAKE_GH_STATE": state}
    result = runner.invoke(cli, ["remove", "--merged", "--yes"], env=env)
    assert result.exit_code == ExitCode.OK, result.output
    assert note in result.output
    assert pr_worktrees[0].exists()


@pytest.mark.usefixtures("pr_gh")
def test_remove_merged_skips_a_pull_request_branch_with_new_commits(
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A landed PR that ends before the branch tip leaves the worktree."""
    commit_files(pr_worktrees[0], {"more.txt": "more\n"})
    monkeypatch.setenv("FAKE_GH_STATE", "MERGED")
    result = runner.invoke(cli, ["remove", "--merged", "--yes"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (
        "merged pull request #7 does not contain the branch's latest" in result.output
    )
    assert pr_worktrees[0].exists()
    assert not pr_worktrees[1].exists()


@pytest.mark.usefixtures("pr_gh")
def test_remove_merged_reports_a_pull_request_a_commit_closed(
    runner: CliRunner,
    pr_worktrees: tuple[Path, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A PR a commit closed is reported as landed when it ends before the tip."""
    commit_files(pr_worktrees[0], {"more.txt": "more\n"})
    monkeypatch.setenv("FAKE_GH_STATE", "CLOSED")
    monkeypatch.setenv("FAKE_GH_CLOSER", "Commit")
    result = runner.invoke(cli, ["remove", "--merged", "--yes"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (
        "landed pull request #7 does not contain the branch's latest" in result.output
    )
    assert pr_worktrees[0].exists()


def test_remove_inside_a_task_worktree(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cd_file: Path,
) -> None:
    """A task's worktree goes with its branch, and the shell moves to the task."""
    folder = make_task(tmp_path / "fix-login")
    monkeypatch.chdir(make_task_member(folder, project, "u/test/fix-login"))
    result = runner.invoke(cli, ["remove"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not (folder / "proj").exists()
    assert "u/test/fix-login" not in local_branches(project)
    assert task.task_at(folder) is not None
    assert same_path(cd_file.read_text(), folder)


@pytest.mark.parametrize("name", ["fix-login", "u/test/fix-login"])
def test_remove_by_name_finds_a_task_worktree(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    name: str,
) -> None:
    """From main/, a name finds the task worktree made for its branch."""
    folder = make_task(tmp_path / "fix-login")
    make_task_member(folder, project, "u/test/fix-login")
    result = runner.invoke(cli, ["remove", name])
    assert result.exit_code == ExitCode.OK, result.output
    assert not (folder / "proj").exists()
    assert "u/test/fix-login" not in local_branches(project)


def test_remove_by_name_finds_a_task_worktree_by_its_branch(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """The branch a task worktree has checked out finds it; one it left does not."""
    member = make_task_member(
        make_task(tmp_path / "fix-login"),
        project,
        "u/test/fix-login",
    )
    git(member, "switch", "-q", "-c", "u/test/other")
    result = runner.invoke(cli, ["remove", "fix-login"])
    assert result.exit_code == ExitCode.FAILURE
    assert "no worktree for branch 'u/test/fix-login'" in result.output
    assert member.is_dir()
    result = runner.invoke(cli, ["remove", "other"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not member.exists()
    assert {"u/test/fix-login", "u/test/other"} <= local_branches(project)


def test_remove_by_name_prefers_the_task_worktree_holding_the_branch(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A name finds the task worktree on its branch, not one that left it."""
    switched = make_task_member(
        make_task(tmp_path / "a" / "fix-login"),
        project,
        "u/test/fix-login",
    )
    git(switched, "switch", "-q", "-c", "u/test/other")
    holder = make_task(tmp_path / "b" / "fix-login") / "proj"
    git(project.main, "worktree", "add", "-q", str(holder), "u/test/fix-login")
    result = runner.invoke(cli, ["remove", "fix-login"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not holder.exists()
    assert switched.is_dir()


def test_remove_by_name_skips_other_worktrees_outside_the_layout(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A name never finds a worktree made by hand outside the layout."""
    elsewhere = make_worktree(project, "u/test/feat", tmp_path / "elsewhere")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.FAILURE
    assert "no worktree for branch 'u/test/feat'" in result.output
    assert elsewhere.is_dir()


def test_remove_treats_a_worktree_under_worktrees_as_the_layouts(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    cd_file: Path,
) -> None:
    """A task config beside a worktree under worktrees/ doesn't make it a task's."""
    path = make_worktree(project, "u/test/feat")
    make_task(path.parent)
    monkeypatch.chdir(path)
    result = runner.invoke(cli, ["remove"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "u/test/feat" not in local_branches(project)
    assert same_path(cd_file.read_text(), project.main)


def test_remove_task_worktree_keeps_a_switched_branch(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a branch git-wt made for the worktree, while checked out there, goes."""
    member = make_task_member(
        make_task(tmp_path / "fix-login"),
        project,
        "u/test/fix-login",
    )
    git(member, "switch", "-q", "-c", "u/test/other")
    monkeypatch.chdir(member)
    result = runner.invoke(cli, ["remove"])
    assert result.exit_code == ExitCode.OK, result.output
    assert {"u/test/fix-login", "u/test/other"} <= local_branches(project)
    assert "kept branch 'u/test/other'" in result.output


def test_remove_task_worktree_keeps_a_branch_git_wt_did_not_make(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch with no record that git-wt made it for the worktree stays."""
    member = make_task_member(
        make_task(tmp_path / "fix-login"),
        project,
        "u/test/fix-login",
    )
    key = branch_config_key("u/test/fix-login", task.TASK_BRANCH_KEY)
    git(project.main, "config", "--unset", key)
    monkeypatch.chdir(member)
    result = runner.invoke(cli, ["remove"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not member.exists()
    assert "u/test/fix-login" in local_branches(project)


def test_remove_task_worktree_with_a_broken_task_config_deletes_its_branch(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The branch record, not the task config, decides; the broken one is reported."""
    folder = make_task(tmp_path / "fix-login")
    member = make_task_member(folder, project, "u/test/fix-login")
    (folder / task.TASK_CONFIG).write_text("version = 99\n")
    monkeypatch.chdir(member)
    result = runner.invoke(cli, ["remove"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not member.exists()
    assert "u/test/fix-login" not in local_branches(project)
    assert "⚠" in result.output


@pytest.mark.usefixtures("fake_gh")
def test_remove_merged_includes_task_worktrees(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """--merged removes a task's worktree and leaves its task folder."""
    folder = make_task(tmp_path / "merged")
    member = make_task_member(folder, project, "u/test/merged")
    result = runner.invoke(cli, ["remove", "--merged", "--yes"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not member.exists()
    assert "u/test/merged" not in local_branches(project)
    assert task.task_at(folder) is not None


def test_remove_by_name_reads_no_task_config_for_a_layout_worktree(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A name found under worktrees/ says nothing about other task folders."""
    make_worktree(project, "u/test/feat")
    broken = make_task(tmp_path / "broken")
    make_task_member(broken, project, "u/test/broken")
    (broken / task.TASK_CONFIG).write_text("[")
    result = runner.invoke(cli, ["remove", "feat"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "⚠" not in result.output


def test_remove_by_name_shows_the_fix_for_a_deleted_task_folder(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A task folder deleted by hand leaves an entry git lists; the error says how."""
    folder = make_task(tmp_path / "fix-login")
    make_task_member(folder, project, "u/test/fix-login")
    shutil.rmtree(folder)
    result = runner.invoke(cli, ["remove", "fix-login"])
    assert result.exit_code == ExitCode.FAILURE
    assert "worktree remove" in result.output
