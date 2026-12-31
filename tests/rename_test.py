# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt rename``."""

import errno
import shutil
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt import change_requests, task, worktree
from git_wt.cli import cli
from git_wt.errors import ExitCode, GitError
from git_wt.external_clis import git as git_cli
from git_wt.project import Project, canonical_path_on_disk
from tests.conftest import (
    FORK_PR_BRANCH,
    GH_NOT_ON_GITHUB,
    GLAB_NOT_ON_GITLAB,
    SAME_REPO_PR_BRANCH,
    branch_of,
    git,
    make_pr_worktree,
    make_task,
    make_task_member,
    make_worktree,
    publish_pull_request,
    same_path,
    write_script,
)


def assert_link_format(admin_dir: Path, wt_path: Path, *, relative: bool) -> None:
    """Assert that ``admin_dir/gitdir`` and ``wt_path/.git`` link with ``relative``."""
    raw_gitdir = (admin_dir / "gitdir").read_text().strip()
    dot_git_line = (wt_path / ".git").read_text().strip()
    assert raw_gitdir
    assert dot_git_line.startswith("gitdir:")
    raw_dot_git = dot_git_line.removeprefix("gitdir:").strip()
    assert raw_dot_git
    assert (not Path(raw_gitdir).is_absolute()) is relative
    assert (not Path(raw_dot_git).is_absolute()) is relative
    assert same_path(admin_dir / raw_gitdir, wt_path / ".git")
    assert same_path(wt_path / raw_dot_git, admin_dir)


# Fake gh where current repo is o/new-r, o/old-r redirects to o/new-r,
# other/r stays other/r, and gone/r returns NOT_FOUND.
REDIRECT_GH = """\
case "$1 $2" in
    "repo view")
        echo '{"nameWithOwner": "o/new-r", "url": "https://github.com/o/new-r"}'
        ;;
    "api graphql")
        owner=""
        name=""
        while [ $# -gt 0 ]; do
            case "$1=${2:-}" in
                -f=owner=*) owner=${2#owner=} ;;
                -f=name=*) name=${2#name=} ;;
            esac
            shift
        done
        case "$owner/$name" in
            o/old-r)
                echo '{"data":{"repository":{"nameWithOwner":"o/new-r","url":"https://github.com/o/new-r"}}}'
                ;;
            other/r)
                echo '{"data":{"repository":{"nameWithOwner":"other/r","url":"https://github.com/other/r"}}}'
                ;;
            gone/r)
                printf '{"data":{"repository":null},'
                printf '"errors":[{"type":"NOT_FOUND","message":"not found"}]}\n'
                exit 1
                ;;
            *)
                echo "unexpected repo lookup: $owner/$name" >&2
                exit 1
                ;;
        esac
        ;;
    *)
        echo "unexpected gh call: $*" >&2
        exit 1
        ;;
esac
"""


def test_rename_bare_name_from_main(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A bare name renames the sibling folder, repairs worktrees, and cds the shell."""
    make_worktree(project, "u/test/feat")
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "renamed"])
    assert result.exit_code == ExitCode.OK, result.output
    moved = Project(project.root.with_name("renamed"))
    assert not project.root.exists()
    assert moved.main.is_dir()
    assert same_path(cd_file.read_text(), moved.main)
    wt = moved.worktree_path("u/test/feat")
    assert branch_of(wt) == "u/test/feat"
    recorded = git(moved.main, "config", "--local", "--get", "git-wt.project-root")
    assert same_path(recorded.strip(), moved.root)
    monkeypatch.chdir(moved.main)
    listed = runner.invoke(cli, ["list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    assert "feat" in listed.stdout
    assert "missing" not in listed.stdout


def test_rename_from_internal_worktree_moves_shell_to_new_worktree(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Running rename from inside a worktree moves the shell to its new location."""
    wt = make_worktree(project, "u/test/feat")
    sub = wt / "nested"
    sub.mkdir()
    monkeypatch.chdir(sub)
    result = runner.invoke(cli, ["rename", "renamed"])
    assert result.exit_code == ExitCode.OK, result.output
    moved = Project(project.root.with_name("renamed"))
    assert same_path(cd_file.read_text(), moved.worktree_path("u/test/feat") / "nested")


def test_rename_to_other_directory_path(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path containing `/` moves the project there and keeps matching task names."""
    wt = make_worktree(project, "u/test/feat")
    assert wt.is_dir()
    folder = make_task(tmp_path / "tasks" / "fix")
    member = make_task_member(folder, project, "u/test/fix")
    target_parent = tmp_path / "archive"
    target_parent.mkdir()
    target = target_parent / "proj"
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", str(target)])
    assert result.exit_code == ExitCode.OK, result.output
    assert target.is_dir()
    assert same_path(cd_file.read_text(), target / "main")
    assert branch_of(member) == "u/test/fix"
    updated_task = task.task_at(folder)
    assert updated_task is not None
    assert [p.resolve() for p in updated_task.projects] == [target.resolve()]


def test_rename_supports_tilde_target_path(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A target starting with ``~`` expands against HOME."""
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "archive").mkdir()
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "~/archive/moved-app"])
    assert result.exit_code == ExitCode.OK, result.output
    assert (tmp_path / "archive" / "moved-app" / "main").is_dir()


def test_rename_relative_path_resolves_from_cwd(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A relative target containing `/` resolves from cwd, not project.root.parent."""
    (tmp_path / "archive").mkdir()
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "../../archive/moved"])
    assert result.exit_code == ExitCode.OK, result.output
    moved = tmp_path / "archive" / "moved"
    assert (moved / "main").is_dir()
    assert same_path(cd_file.read_text(), moved / "main")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS case-insensitive APFS")
def test_rename_case_only_on_macos(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A case-only rename on macOS updates internal, task, and standalone links."""
    project.record_root()
    make_worktree(project, "u/test/feat")
    standalone = tmp_path / "agent-wt"
    make_worktree(project, "u/test/agent", standalone)
    folder = make_task(tmp_path / "tasks" / "fix")
    make_task_member(folder, project, "u/test/fix")
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "Proj"])
    assert result.exit_code == ExitCode.OK, result.output
    renamed_root = project.root.with_name("Proj")
    assert canonical_path_on_disk(renamed_root).name == "Proj"
    assert canonical_path_on_disk(folder / "Proj").name == "Proj"
    assert branch_of(folder / "Proj") == "u/test/fix"
    recorded = git(
        renamed_root / "main",
        "config",
        "--local",
        "--get",
        "git-wt.project-root",
    ).strip()
    assert Path(recorded).name == "Proj"
    updated_task = task.task_at(folder)
    assert updated_task is not None
    assert [p.name for p in updated_task.projects] == ["Proj"]
    monkeypatch.chdir(renamed_root / "main")
    listed = runner.invoke(cli, ["list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    assert "feat" in listed.stdout
    assert "fix" in listed.stdout
    switched = runner.invoke(cli, ["switch", "feat"])
    assert switched.exit_code == ExitCode.OK, switched.output
    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output
    removed = runner.invoke(cli, ["remove", "feat"])
    assert removed.exit_code == ExitCode.OK, removed.output
    # Chained rename still recognizes the standalone worktree.
    chained = runner.invoke(cli, ["rename", "api"])
    assert chained.exit_code == ExitCode.OK, chained.output
    common = git(standalone, "rev-parse", "--git-common-dir").strip()
    assert same_path(Path(common), tmp_path / "api" / "main" / ".git")


@pytest.mark.skipif(
    not git_cli.supports_relative_worktrees(),
    reason="requires Git 2.48+",
)
def test_rename_cloned_project_with_relative_worktrees(
    tmp_path: Path,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A project cloned with relative worktrees renames internal and task checkouts."""
    root = tmp_path / "app"
    cloned = runner.invoke(cli, ["clone", str(origin), str(root)])
    assert cloned.exit_code == ExitCode.OK, cloned.output
    git(root / "main", "config", "user.name", "Test User")
    monkeypatch.chdir(root / "main")
    assert runner.invoke(cli, ["add", "feat"]).exit_code == ExitCode.OK
    folder = tmp_path / "tasks" / "fix"
    assert (
        runner.invoke(cli, ["task", "new", str(folder), str(root)]).exit_code
        == ExitCode.OK
    )
    raw_task_ptr = (folder / "app" / ".git").read_text().removeprefix("gitdir:").strip()
    assert not Path(raw_task_ptr).is_absolute()
    result = runner.invoke(cli, ["rename", "new-app"])
    assert result.exit_code == ExitCode.OK, result.output
    moved = Project(tmp_path / "new-app")
    assert branch_of(moved.worktree_path("u/test/feat")) == "u/test/feat"
    assert not (folder / "app").exists()
    assert branch_of(folder / "new-app") == "u/test/fix"
    assert_link_format(
        moved.main / ".git" / "worktrees" / "feat",
        moved.worktree_path("u/test/feat"),
        relative=True,
    )
    assert_link_format(
        moved.main / ".git" / "worktrees" / "app",
        folder / "new-app",
        relative=True,
    )
    updated_task = task.task_at(folder)
    assert updated_task is not None
    assert [p.resolve() for p in updated_task.projects] == [moved.root.resolve()]


def test_rename_renames_task_worktree_and_follows_shell_in_task(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task subfolder matching the old name is renamed, and shell cwd follows it."""
    folder = make_task(project.root.parent / "tasks" / "fix")
    member = make_task_member(folder, project, "u/test/fix")
    make_task_member(folder, other_project, "u/test/fix")
    monkeypatch.chdir(member)
    result = runner.invoke(cli, ["rename", "api"])
    assert result.exit_code == ExitCode.OK, result.output
    assert not (folder / "proj").exists()
    renamed_member = folder / "api"
    assert branch_of(renamed_member) == "u/test/fix"
    assert same_path(cd_file.read_text(), renamed_member)
    updated_task = task.task_at(folder)
    assert updated_task is not None
    assert [p.resolve() for p in updated_task.projects] == [
        project.root.with_name("api").resolve(),
        other_project.root.resolve(),
    ]


def test_rename_keeps_task_worktree_on_name_collision(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When <task>/<new-name> already exists, keep <task>/<old-name> and warn."""
    folder = make_task(tmp_path / "tasks" / "fix")
    member = make_task_member(folder, project, "u/test/fix")
    blocker = folder / "api"
    blocker.mkdir()
    (blocker / "keep.txt").write_text("mine\n")
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "api"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "already exists" in result.output
    assert (blocker / "keep.txt").read_text() == "mine\n"
    assert branch_of(member) == "u/test/fix"
    updated_task = task.task_at(folder)
    assert updated_task is not None
    assert [p.resolve() for p in updated_task.projects] == [
        project.root.with_name("api").resolve(),
    ]


def test_rename_keeps_custom_task_subfolder_name(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task worktree with a custom folder name stays at that name and is repaired."""
    folder = make_task(tmp_path / "tasks" / "fix")
    custom = make_worktree(project, "u/test/fix", folder / "custom")
    task.mark_task_branch(project, "u/test/fix")
    found = task.task_at(folder)
    assert found is not None
    found.record_project(project)
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "api"])
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(custom) == "u/test/fix"
    assert not (folder / "api").exists()


def test_rename_updates_task_config_when_task_worktree_was_deleted(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if a task subfolder was deleted manually, .git-wt-task.toml is updated."""
    folder = make_task(tmp_path / "tasks" / "fix")
    member = make_task_member(folder, project, "u/test/fix")
    shutil.rmtree(member)
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "api"])
    assert result.exit_code == ExitCode.OK, result.output
    updated_task = task.task_at(folder)
    assert updated_task is not None
    assert [p.resolve() for p in updated_task.projects] == [
        project.root.with_name("api").resolve(),
    ]
    monkeypatch.chdir(folder)
    removed = runner.invoke(cli, ["task", "remove"])
    assert removed.exit_code == ExitCode.OK, removed.output
    assert not folder.exists()


@pytest.mark.usefixtures("in_main")
@pytest.mark.parametrize(
    ("target_kind", "expected"),
    [
        ("existing", "already exists"),
        ("same", "already at"),
        ("inside-self", "inside itself"),
        ("ancestor", "ancestor"),
        ("missing-parent", "parent directory does not exist"),
        ("inside-other", "inside another git-wt managed project"),
        ("inside-task", "inside a git-wt task folder"),
        ("nested-inside-task", "inside a git-wt task folder"),
        ("dot", "invalid destination"),
        ("dotdot", "invalid destination"),
    ],
)
def test_rename_validation_errors(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    target_kind: str,
    expected: str,
) -> None:
    """Invalid destinations fail before touching the project on disk."""
    base = project.root.parent
    existing = base / "taken"
    existing.mkdir()
    folder = make_task(base / "tasks" / "fix")
    nested_in_task = folder / "sub"
    nested_in_task.mkdir()
    targets = {
        "existing": "taken",
        "same": "proj",
        "inside-self": str(project.root / "nested"),
        "ancestor": str(base),
        "missing-parent": str(base / "no-such-parent" / "new"),
        "inside-other": str(other_project.root / "nested"),
        "inside-task": str(folder / "nested"),
        "nested-inside-task": str(nested_in_task / "nested"),
        "dot": ".",
        "dotdot": "..",
    }
    result = runner.invoke(cli, ["rename", targets[target_kind]])
    assert result.exit_code == ExitCode.FAILURE
    assert expected in result.output
    assert project.root.is_dir()


def test_rename_cross_filesystem_error_suggests_mv_and_repair(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An EXDEV rename failure explains how to mv and run git-wt repair."""

    def fail_exdev(_self: Path, _target: Path) -> Path:
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.chdir(project.main)
    monkeypatch.setattr(Path, "rename", fail_exdev)
    result = runner.invoke(cli, ["rename", "moved"])
    assert result.exit_code == ExitCode.FAILURE
    assert "across filesystems" in result.output
    assert "git-wt repair" in result.output


def test_rename_updates_redirected_pr_urls_and_keeps_unrelated_ones(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Redirected GitHub repo PR URLs update; unrelated or missing repos stay intact."""
    write_script(bin_dir / "gh", REDIRECT_GH)
    publish_pull_request(origin, 7, {"a.txt": "a\n"})
    publish_pull_request(origin, 8, {"b.txt": "b\n"}, head="gh/bob/8/head")
    publish_pull_request(origin, 9, {"c.txt": "c\n"})
    make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    make_pr_worktree(project, 8, SAME_REPO_PR_BRANCH, "gh/bob/8/head")
    make_pr_worktree(project, 9, "pr/carol/pr-9-gone", "carol:gone")
    change_requests.record_checkout_url(
        project.main,
        FORK_PR_BRANCH,
        "https://github.com/o/old-r/pull/7",
    )
    change_requests.record_checkout_url(
        project.main,
        SAME_REPO_PR_BRANCH,
        "https://github.com/other/r/pull/8",
    )
    change_requests.record_checkout_url(
        project.main,
        "pr/carol/pr-9-gone",
        "https://github.com/gone/r/pull/9",
    )

    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "new-r"])
    assert result.exit_code == ExitCode.OK, result.output
    moved = Project(project.root.with_name("new-r"))
    urls = {
        branch: f"https://{co.url.repository}/pull/{co.number}"
        for branch, co in worktree.change_request_checkouts(moved).items()
    }
    assert urls[FORK_PR_BRANCH] == "https://github.com/o/new-r/pull/7"
    assert urls[SAME_REPO_PR_BRANCH] == "https://github.com/other/r/pull/8"
    assert urls["pr/carol/pr-9-gone"] == "https://github.com/gone/r/pull/9"


def test_rename_warns_when_gh_fails_to_check_pr_urls(
    project: Project,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing gh never fails the local rename; it warns instead."""
    publish_pull_request(origin, 7, {"a.txt": "a\n"})
    make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "new-r"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "pull request URLs not checked" in result.output
    assert project.root.with_name("new-r").is_dir()


def test_rename_refuses_an_already_moved_project(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A project already moved outside git-wt must run repair before renaming again."""
    project.record_root()
    moved = tmp_path / "manual"
    project.root.rename(moved)
    monkeypatch.chdir(moved / "main")
    result = runner.invoke(cli, ["rename", "again"])
    assert result.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in result.output
    assert moved.is_dir()


def test_rename_keeps_standalone_external_worktree_folder_name(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A standalone external worktree is re-linked without renaming its folder."""
    standalone = tmp_path / "agent-worktrees" / project.root.name
    make_worktree(project, "u/test/agent", standalone)
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "new-app"])
    assert result.exit_code == ExitCode.OK, result.output
    assert standalone.is_dir()
    assert not (tmp_path / "agent-worktrees" / "new-app").exists()
    assert branch_of(standalone) == "u/test/agent"


def test_rename_rejects_symlinks_and_own_external_worktree(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dangling/live symlinks at dest and moving into own worktree are refused."""
    monkeypatch.chdir(project.main)

    # Dangling symlink at destination must not be dereferenced.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    dangling = tmp_path / "dangling-dest"
    dangling.symlink_to(elsewhere / "target")
    res_dangling = runner.invoke(cli, ["rename", "dangling-dest"])
    assert res_dangling.exit_code == ExitCode.FAILURE
    assert "already exists" in res_dangling.output
    assert not (elsewhere / "target").exists()

    # Live symlink pointing at project.root must also be refused.
    alias = tmp_path / "proj-alias"
    alias.symlink_to(project.root)
    res_alias = runner.invoke(cli, ["rename", "proj-alias"])
    assert res_alias.exit_code == ExitCode.FAILURE
    assert "already exists" in res_alias.output

    # Moving inside own standalone external worktree must be refused.
    standalone = tmp_path / "agent-wt"
    make_worktree(project, "u/test/agent", standalone)
    res_own_wt = runner.invoke(cli, ["rename", str(standalone / "nested")])
    assert res_own_wt.exit_code == ExitCode.FAILURE
    assert "inside its own worktree" in res_own_wt.output
    assert project.root.is_dir()


def test_rename_treats_symlink_to_task_worktree_as_collision(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A symlink at <task>/<new-name> pointing to <task>/<old-name> is a collision."""
    folder = make_task(tmp_path / "tasks" / "fix")
    member = make_task_member(folder, project, "u/test/fix")
    (folder / "api").symlink_to(member)
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "api"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "already exists" in result.output
    assert (folder / "api").is_symlink()
    assert branch_of(member) == "u/test/fix"


@pytest.mark.parametrize(
    "case",
    [
        (
            "git_wt.external_clis.git.config_set",
            GitError("simulated repair failure"),
            ExitCode.GIT,
        ),
        (
            "git_wt.repair._write_regular_text",
            OSError(errno.EACCES, "permission denied"),
            ExitCode.FAILURE,
        ),
    ],
)
def test_rename_post_move_repair_failure_reports_move_and_follows_shell(
    project: Project,
    runner: CliRunner,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: tuple[str, Exception, ExitCode],
) -> None:
    """A repair error after moving still moves the shell and points at git-wt repair."""
    target_attr, error, expected_code = case
    make_worktree(project, "u/test/feat")

    def fail(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(target_attr, fail)
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "moved-app"])
    assert result.exit_code == expected_code
    assert "moved" in result.output
    assert "git-wt repair" in result.output
    moved = project.root.with_name("moved-app")
    assert moved.is_dir()
    assert same_path(cd_file.read_text(), moved / "main")


def test_rename_warns_on_corrupt_task_config(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A corrupt .git-wt-task.toml warns during rename while links still repair."""
    folder = make_task(tmp_path / "tasks" / "fix")
    member = make_task_member(folder, project, "u/test/fix")
    (folder / task.TASK_CONFIG).write_text("not = [valid\n")
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "api"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "could not read task config" in result.output
    assert branch_of(member) == "u/test/fix"


def test_rename_mixed_case_cross_host_and_partial_graphql_error(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mixed-case repo identity matches, cross-host is skipped, errors warn per repo."""
    log = project.root.parent / "gh-redirect-log"
    script = f"""\
printf '%s\\n' "$*" >> "{log}"
case "$1 $2" in
    "repo view")
        echo '{{"nameWithOwner": "Org/New-R", "url": "https://github.com/Org/New-R"}}'
        ;;
    "api graphql")
        owner=""
        name=""
        while [ $# -gt 0 ]; do
            case "$1=${{2:-}}" in
                -f=owner=*) owner=${{2#owner=}} ;;
                -f=name=*) name=${{2#name=}} ;;
            esac
            shift
        done
        case "$owner/$name" in
            org/old-r)
                printf '{{"data":{{"repository":'
                printf '{{"nameWithOwner":"Org/New-R",'
                printf '"url":"https://github.com/Org/New-R"}}}}}}\\n'
                ;;
            broken/r)
                echo "gh: HTTP 500 internal error" >&2
                exit 1
                ;;
            *)
                echo "unexpected repo lookup: $owner/$name" >&2
                exit 1
                ;;
        esac
        ;;
    *) exit 1 ;;
esac
"""
    write_script(bin_dir / "gh", script)
    publish_pull_request(origin, 7, {"a.txt": "a\n"})
    publish_pull_request(origin, 8, {"b.txt": "b\n"}, head="gh/bob/8/head")
    publish_pull_request(origin, 10, {"c.txt": "c\n"})
    make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    make_pr_worktree(project, 8, SAME_REPO_PR_BRANCH, "gh/bob/8/head")
    make_pr_worktree(project, 10, "pr/dave/pr-10-ghe", "dave:ghe")
    change_requests.record_checkout_url(
        project.main,
        FORK_PR_BRANCH,
        "https://github.com/org/old-r/pull/7",
    )
    change_requests.record_checkout_url(
        project.main,
        SAME_REPO_PR_BRANCH,
        "https://github.com/broken/r/pull/8",
    )
    change_requests.record_checkout_url(
        project.main,
        "pr/dave/pr-10-ghe",
        "https://ghe.example.com/org/old-r/pull/10",
    )

    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "new-r"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "could not check redirect for github.com/broken/r" in result.output
    assert "ghe.example.com" not in log.read_text()

    moved = Project(project.root.with_name("new-r"))
    urls = {
        branch: f"https://{co.url.repository}/pull/{co.number}"
        for branch, co in worktree.change_request_checkouts(moved).items()
    }
    assert urls[FORK_PR_BRANCH] == "https://github.com/org/new-r/pull/7"
    assert urls[SAME_REPO_PR_BRANCH] == "https://github.com/broken/r/pull/8"
    assert urls["pr/dave/pr-10-ghe"] == "https://ghe.example.com/org/old-r/pull/10"

    # Drop the broken/cross-host branches and verify mixed-case identity is idempotent.
    git(moved.main, "config", "--unset", f"branch.{SAME_REPO_PR_BRANCH}.git-wt-pr-url")
    git(moved.main, "config", "--unset", "branch.pr/dave/pr-10-ghe.git-wt-pr-url")
    log.write_text("")
    monkeypatch.chdir(moved.main)
    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output
    assert "api graphql" not in log.read_text()


@pytest.mark.usefixtures("providers_missing")
def test_rename_is_quiet_when_gh_is_missing(
    project: Project,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing gh silently skips PR URL redirect checks without warning."""
    publish_pull_request(origin, 7, {"a.txt": "a\n"})
    make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "new-r"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "pull request URLs not checked" not in result.output


def test_rename_is_quiet_when_not_on_github(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A non-GitHub repository skips PR URL checks without warning."""
    write_script(bin_dir / "gh", f"printf '%s\\n' '{GH_NOT_ON_GITHUB}' >&2\nexit 1")
    write_script(bin_dir / "glab", f"printf '%s\\n' '{GLAB_NOT_ON_GITLAB}' >&2\nexit 1")
    publish_pull_request(origin, 7, {"a.txt": "a\n"})
    make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    monkeypatch.chdir(project.main)
    result = runner.invoke(cli, ["rename", "new-r"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "pull request URLs not checked" not in result.output
