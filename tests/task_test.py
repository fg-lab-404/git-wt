# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for task folders and ``git-wt task``."""

import contextlib
import errno
import os
import shutil
import threading
import time
from pathlib import Path
from typing import NoReturn

import pytest
from click.testing import CliRunner, Result

from git_wt import locking, task, worktree
from git_wt.cli import cli
from git_wt.config import ProjectConfig
from git_wt.console import tilde_path
from git_wt.errors import ConfigError, ExitCode, GitWtError
from git_wt.external_clis.git import branch_config_key, fetch
from git_wt.project import Project
from git_wt.task import Task
from git_wt.worktree import (
    BranchSourceType,
    CreationOptions,
    RemovalOptions,
    RemovedWorktree,
    Worktree,
)
from tests.conftest import (
    branch_of,
    commit_files,
    copy_project,
    git,
    local_branches,
    make_config,
    make_task,
    make_task_member,
    make_worktree,
    push_files,
    same_path,
    upstream_of,
    write_config,
    write_files,
)

BRANCH = "u/test/fix-login"


@pytest.fixture
def tasks(tmp_path: Path) -> Path:
    """Return the folder that holds this test's task folders."""
    return tmp_path / "tasks"


@pytest.fixture
def in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the test from ``tmp_path``."""
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def in_task(tasks: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Run the test from task folder ``fix-login``, which holds no worktree yet."""
    folder = make_task(tasks / "fix-login")
    monkeypatch.chdir(folder)
    return folder


@pytest.fixture
def in_solo_task(in_task: Path, project: Project) -> Path:
    """Run the test from task ``fix-login``, holding a worktree of ``project``."""
    make_task_member(in_task, project, BRANCH)
    return in_task


@pytest.fixture
def in_full_task(in_solo_task: Path, other_project: Project) -> Path:
    """Run the test from task ``fix-login``, holding a worktree of each project."""
    make_task_member(in_solo_task, other_project, BRANCH)
    return in_solo_task


@pytest.fixture
def twin(origin: Path, templates: tuple[Path, Path], tmp_path: Path) -> Project:
    """Return a project whose folder has the same name as ``project``'s."""
    return copy_project(templates, origin, tmp_path / "twin" / "proj")


@pytest.fixture(params=["twin/proj", "cased/Proj"])
def namesake(
    request: pytest.FixtureRequest,
    origin: Path,
    templates: tuple[Path, Path],
    tmp_path: Path,
) -> Project:
    """Return a project whose folder name is ``project``'s, as is or in another case."""
    return copy_project(templates, origin, tmp_path / request.param)


def _run(runner: CliRunner, *args: object) -> Result:
    """Run ``git-wt task`` with ``args``."""
    return runner.invoke(cli, ["task", *map(str, args)])


def test_open_task_writes_a_task_config_task_at_reads_back(tmp_path: Path) -> None:
    """A new task config lists no project; an unused new task is rolled back on exit."""
    folder = task.normalize_task_folder_path(tmp_path / "t")
    with task.open_task(folder) as made:
        assert task.task_at(folder) == made == Task(folder)
        assert made.config_path.read_bytes() == task.task_config_text()
    assert not folder.exists()


@pytest.mark.parametrize(
    ("name", "topic"),
    [("fix-login", "fix-login"), ("Login Page", "login-page"), ("𠀀x", "𠀀x")],
)
def test_task_topic_is_the_normalized_folder_name(
    tmp_path: Path,
    name: str,
    topic: str,
) -> None:
    """A task's topic is its folder's name, normalized as `git-wt add` does."""
    assert Task(tmp_path / name).topic == topic


def test_open_task_rolls_back_the_folders_it_made(tmp_path: Path) -> None:
    """An unused new task goes with the parent folders made for it."""
    with task.open_task(tmp_path / "a" / "b" / "t"):
        pass
    assert not (tmp_path / "a").exists()


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("version = 2\n", "newer than this git-wt supports"),
        ('version = "1"\n', "'version' must be an integer"),
        ("version = \n", "invalid TOML"),
        ('projects = "/a"\n', "'projects' must be a list of strings"),
        ('projects = ["a"]\n', "'projects' must hold absolute paths"),
    ],
)
def test_task_at_rejects_a_bad_task_config(
    tmp_path: Path,
    text: str,
    problem: str,
) -> None:
    """A task config git-wt would not write is a config error."""
    (tmp_path / task.TASK_CONFIG).write_text(text)
    with pytest.raises(ConfigError, match=problem):
        task.task_at(tmp_path)


def test_a_bad_task_config_exits_with_the_config_code(
    runner: CliRunner,
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Task commands stop on a task config they can't read."""
    folder = make_task(tasks / "fix-login")
    (folder / task.TASK_CONFIG).write_text("version = 2\n")
    monkeypatch.chdir(folder)
    assert _run(runner, "list").exit_code == ExitCode.CONFIG


def test_task_new_creates_a_worktree_of_each_repo(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    in_tmp: Path,
    cd_file: Path,
) -> None:
    """Each repo gets a worktree named after its project, on the topic's branch."""
    result = _run(runner, "new", "tasks/fix-login", project.root, other_project.main)
    assert result.exit_code == ExitCode.OK, result.output
    folder = in_tmp / "tasks" / "fix-login"
    roots = (project.root.resolve(), other_project.root.resolve())
    assert task.task_at(folder) == Task(folder.resolve(), roots)
    for owner in (project, other_project):
        member = folder / owner.root.name
        assert branch_of(member) == BRANCH
        assert worktree.worktree_at_path(owner, member) is not None
        made = git(
            owner.main,
            "config",
            branch_config_key(BRANCH, task.TASK_BRANCH_KEY),
        )
        assert made.strip() == "true"
    assert same_path(cd_file.read_text(), folder)


def test_task_new_refuses_a_branch_only_a_remote_has(
    project: Project,
    runner: CliRunner,
    origin: Path,
    tasks: Path,
) -> None:
    """Without --remote, the task's branch on a remote is not taken."""
    push_files(origin, {"remote.txt": "x\n"}, branch=BRANCH)
    result = _run(runner, "new", tasks / "fix-login", project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert f"origin/{BRANCH} exists; pass --remote to check it out" in result.output
    assert BRANCH not in local_branches(project)


def test_task_new_remote_takes_the_branch_from_a_remote(
    project: Project,
    runner: CliRunner,
    origin: Path,
    tasks: Path,
) -> None:
    """With --remote, the template's branch a remote has is checked out, tracking it."""
    push_files(origin, {"remote.txt": "x\n"}, branch=BRANCH)
    result = _run(runner, "new", "--remote", tasks / "fix-login", project.root)
    assert result.exit_code == ExitCode.OK, result.output
    member = tasks / "fix-login" / project.root.name
    assert branch_of(member) == BRANCH
    assert upstream_of(member) == f"origin/{BRANCH}"


def test_task_add_remote_takes_the_topic_as_given(
    project: Project,
    runner: CliRunner,
    origin: Path,
    in_task: Path,
) -> None:
    """With no remote on the template's branch, the topic's own branch is taken."""
    push_files(origin, {"remote.txt": "x\n"}, branch="fix-login")
    result = _run(runner, "add", "--remote", project.root)
    assert result.exit_code == ExitCode.OK, result.output
    member = in_task / project.root.name
    assert branch_of(member) == "fix-login"
    assert upstream_of(member) == "origin/fix-login"


def test_task_new_remote_succeeds_when_templated_branch_is_busy(
    project: Project,
    runner: CliRunner,
    origin: Path,
    tasks: Path,
) -> None:
    """Pre-validation does not reject --remote when the templated branch is busy."""
    make_worktree(project, BRANCH)
    push_files(origin, {"remote.txt": "x\n"}, branch="fix-login")
    result = _run(runner, "new", "--remote", tasks / "fix-login", project.root)
    assert result.exit_code == ExitCode.OK, result.output
    member = tasks / "fix-login" / project.root.name
    assert branch_of(member) == "fix-login"
    assert upstream_of(member) == "origin/fix-login"


def test_task_new_uses_each_repos_template(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """Every repo builds the topic's branch with its own template."""
    write_config(other_project, make_config(template="feature/{topic}"))
    result = _run(runner, "new", tasks / "fix-login", project.root, other_project.root)
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(tasks / "fix-login" / "proj") == BRANCH
    assert branch_of(tasks / "fix-login" / "other") == "feature/fix-login"


def test_task_new_topic_is_the_normalized_folder_name(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """The folder is named as `git-wt add` normalizes a name, with a note."""
    result = _run(runner, "new", tasks / "Login Page", project.root)
    assert result.exit_code == ExitCode.OK, result.output
    note = 'name normalized to "login-page" (was "Login Page")'
    assert result.output.count(note) == 1
    folder = tasks / "login-page"
    assert sorted(path.name for path in tasks.iterdir()) == ["login-page"]
    assert task.task_at(folder) == Task(
        folder.resolve(),
        (project.root.resolve(),),
    )
    assert branch_of(folder / "proj") == "u/test/login-page"


@pytest.mark.parametrize("folder", [".", ".."])
def test_task_new_needs_the_folder_name(
    project: Project,
    runner: CliRunner,
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
    folder: str,
) -> None:
    """DIR ends in the task's name, so `.` and `..` are refused."""
    inner = tasks / "inner"
    inner.mkdir(parents=True)
    monkeypatch.chdir(inner)
    result = _run(runner, "new", folder, project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "end the path in the task folder's name" in result.output
    assert not (inner / task.TASK_CONFIG).exists()
    assert not (tasks / task.TASK_CONFIG).exists()


def test_task_new_uses_a_project_once(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """Two paths into the same project give one worktree."""
    result = _run(runner, "new", tasks / "fix-login", project.root, project.main)
    assert result.exit_code == ExitCode.OK, result.output
    assert sorted(p.name for p in (tasks / "fix-login").iterdir()) == [
        task.TASK_CONFIG,
        "proj",
    ]


def test_task_new_refuses_two_projects_with_one_name(
    project: Project,
    namesake: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """Projects whose folder names match, in any case, would share a worktree path."""
    result = _run(runner, "new", tasks / "fix-login", project.root, namesake.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "would share" in result.output
    assert not tasks.exists()


def test_task_new_refuses_a_topic_that_is_no_branch_name(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A topic a repo can't use as a branch stops the task before it exists."""
    result = _run(runner, "new", tasks / ".hidden", project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "proj: invalid branch name" in result.output
    assert not tasks.exists()


def test_task_new_keeps_the_exit_code_of_a_git_error(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A repo whose git config git can't parse exits as a git error, named."""
    with (project.main / ".git" / "config").open("a") as handle:
        handle.write("[broken\n")
    result = _run(runner, "new", tasks / "fix-login", project.root)
    assert result.exit_code == ExitCode.GIT
    assert "proj: git config failed" in result.output
    assert not tasks.exists()


@pytest.mark.parametrize("name", ["7", "PR-7", "MR-7"])
def test_task_new_refuses_a_pull_request_topic(
    project: Project,
    runner: CliRunner,
    tasks: Path,
    name: str,
) -> None:
    """A folder name reading as a pull/merge request stops the task first."""
    result = _run(runner, "new", tasks / name, project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "reads as a pull/merge request" in result.output
    assert not tasks.exists()


def test_task_new_reports_a_folder_with_no_topic(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A folder name with nothing usable for a topic appears in the error."""
    result = _run(runner, "new", tasks / "!!!", project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "!!!: name contains no usable characters" in result.output
    assert not tasks.exists()


def test_task_new_reports_a_repo_outside_every_project(
    project: Project,
    runner: CliRunner,
    tasks: Path,
    tmp_path: Path,
) -> None:
    """A path in no git-wt managed project appears in the error."""
    plain = tmp_path / "plain"
    plain.mkdir()
    result = _run(runner, "new", tasks / "fix-login", project.root, plain)
    assert result.exit_code == ExitCode.FAILURE
    assert f"{plain}: not inside a git-wt managed project" in result.output
    assert not tasks.exists()


@pytest.mark.parametrize("where", ["root", "main", "worktree", "task worktree"])
def test_task_new_refuses_a_folder_inside_a_project(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    tasks: Path,
    where: str,
) -> None:
    """A task folder can't sit in a project, its main/, or any of its worktrees."""
    if where == "root":
        base = project.root
    elif where == "main":
        base = project.main
    elif where == "worktree":
        base = make_worktree(project, "u/test/feat")
    else:
        base = make_task_member(make_task(tasks / "fix-login"), project, BRANCH)
    result = _run(runner, "new", base / "inner", other_project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "is inside the git-wt managed project" in result.output
    assert not (base / "inner").exists()


def test_task_new_refuses_a_folder_with_files(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A folder that already holds files is left untouched."""
    write_files(tasks / "fix-login", {"notes.txt": "keep\n"})
    result = _run(runner, "new", tasks / "fix-login", project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "is not a git-wt task folder" in result.output
    assert [p.name for p in (tasks / "fix-login").iterdir()] == ["notes.txt"]


def test_task_new_refuses_an_existing_task(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """An existing task grows with `task add`, run inside it."""
    make_task(tasks / "fix-login")
    result = _run(runner, "new", tasks / "fix-login", project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "already a task folder" in result.output
    assert "&& git-wt task add <repo>" in result.output


def test_task_new_keeps_the_worktrees_made_before_a_failure(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    tasks: Path,
    cd_file: Path,
) -> None:
    """A repo that fails rolls back alone; the task and its other worktrees stay."""
    write_config(other_project, make_config(post_create=["false"]))
    result = _run(runner, "new", tasks / "fix-login", project.root, other_project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "1 of 2 repo(s) failed: other" in result.output
    assert branch_of(tasks / "fix-login" / "proj") == BRANCH
    assert not (tasks / "fix-login" / "other").exists()
    assert BRANCH not in local_branches(other_project)
    assert task.task_at(tasks / "fix-login") is not None
    assert same_path(cd_file.read_text(), tasks / "fix-login")


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any file")
def test_task_new_goes_on_after_a_filesystem_error(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    tasks: Path,
    cd_file: Path,
) -> None:
    """A repo whose local files can't be copied fails alone; the next one is made."""
    write_config(project, make_config(copy=[".secret"]))
    secret = project.main / ".secret"
    secret.write_text("x\n")
    secret.chmod(0)
    try:
        result = _run(
            runner,
            "new",
            tasks / "fix-login",
            project.root,
            other_project.root,
        )
    finally:
        secret.chmod(0o644)
    assert result.exit_code == ExitCode.FAILURE
    assert "1 of 2 repo(s) failed: proj" in result.output
    assert not (tasks / "fix-login" / "proj").exists()
    assert branch_of(tasks / "fix-login" / "other") == BRANCH
    assert same_path(cd_file.read_text(), tasks / "fix-login")


@pytest.mark.parametrize("existed", [False, True])
def test_task_new_rolls_back_a_task_without_worktrees(
    project: Project,
    runner: CliRunner,
    tasks: Path,
    *,
    existed: bool,
) -> None:
    """When every repo fails, the task config goes, and the folder if it was new."""
    folder = tasks / "fix-login"
    if existed:
        folder.mkdir(parents=True)
    write_config(project, make_config(post_create=["false"]))
    result = _run(runner, "new", folder, project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "1 of 1 repo(s) failed: proj" in result.output
    assert folder.exists() == existed
    assert not (folder / task.TASK_CONFIG).exists()


def test_task_new_hooks_see_the_task_worktree_name(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """post_create runs in the task's worktree, named <topic>/<folder>."""
    hook = 'echo "$GIT_WT_WORKTREE_NAME" > name.txt'
    write_config(project, make_config(post_create=[hook]))
    result = _run(runner, "new", tasks / "fix-login", project.root)
    assert result.exit_code == ExitCode.OK, result.output
    assert (tasks / "fix-login" / "proj" / "name.txt").read_text() == "fix-login/proj\n"


def test_task_new_no_hooks(project: Project, runner: CliRunner, tasks: Path) -> None:
    """--no-hooks skips post_create."""
    write_config(project, make_config(post_create=["touch ran"]))
    result = _run(runner, "new", tasks / "fix-login", project.root, "--no-hooks")
    assert result.exit_code == ExitCode.OK, result.output
    assert not (tasks / "fix-login" / "proj" / "ran").exists()


def test_task_add_from_inside_a_worktree(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    in_solo_task: Path,
    cd_file: Path,
) -> None:
    """`task add` finds the task around the working directory; the shell stays."""
    inner = in_solo_task / "proj" / "sub"
    inner.mkdir()
    with contextlib.chdir(inner):
        result = _run(runner, "add", other_project.root)
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(in_solo_task / "other") == BRANCH
    assert cd_file.read_text() == ""
    roots = (project.root.resolve(), other_project.root.resolve())
    assert task.task_at(in_solo_task) == Task(in_solo_task.resolve(), roots)


@pytest.mark.parametrize("command", ["task add", "add --task"])
def test_joining_a_task_waits_for_its_lock(
    command: str,
    other_project: Project,
    runner: CliRunner,
    in_solo_task: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A command that adds to a task waits while another holds the task's lock."""
    if command == "add --task":
        monkeypatch.chdir(other_project.main)
        args = ["add", "fix-login", "--task", str(in_solo_task)]
    else:
        args = ["task", "add", str(other_project.root)]
    held = threading.Event()
    released: list[float] = []

    def hold() -> None:
        """Hold the task's lock for a moment."""
        with locking.task_lock(in_solo_task.resolve()):
            held.set()
            time.sleep(0.5)
            released.append(time.monotonic())

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait()
    result = runner.invoke(cli, args)
    finished = time.monotonic()
    holder.join()
    assert result.exit_code == ExitCode.OK, result.output
    assert finished >= released[0]


def test_task_add_outside_a_task(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside a task folder, `task add` says how to make one."""
    monkeypatch.chdir(project.main)
    result = _run(runner, "add", project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "not inside a git-wt task folder" in result.output


@pytest.mark.usefixtures("in_solo_task")
def test_task_add_refuses_a_repo_already_in_the_task(
    project: Project,
    runner: CliRunner,
) -> None:
    """A repo whose worktree is already in the task is refused."""
    result = _run(runner, "add", project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "already exists" in result.output


def test_task_list_shows_each_worktree(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    in_full_task: Path,
) -> None:
    """Each row is the folder, branch, local state, and source project."""
    (in_full_task / "other" / "new.txt").write_text("x\n")
    result = _run(runner, "list")
    assert result.exit_code == ExitCode.OK, result.output
    lines = result.output.splitlines()
    assert lines[0] == f"Task {tilde_path(in_full_task)}"
    assert lines[1].split() == ["other", BRANCH, "?1", tilde_path(other_project.root)]
    assert lines[2].split() == ["proj", BRANCH, "clean", tilde_path(project.root)]


def test_task_list_shows_a_worktree_whose_folder_was_deleted(
    project: Project,
    runner: CliRunner,
    in_full_task: Path,
) -> None:
    """A worktree a listed project still has here reads missing once deleted."""
    shutil.rmtree(in_full_task / "proj")
    result = _run(runner, "list")
    assert result.exit_code == ExitCode.OK, result.output
    lines = result.output.splitlines()
    assert lines[2].split() == ["proj", BRANCH, "missing", tilde_path(project.root)]


@pytest.mark.usefixtures("in_full_task")
def test_task_list_shows_a_worktree_git_cannot_read(
    project: Project,
    runner: CliRunner,
) -> None:
    """A worktree whose status git can't read still gets its row, as do the rest."""
    (project.main / ".git" / "worktrees" / "proj" / "index").write_bytes(b"garbage")
    result = _run(runner, "list")
    assert result.exit_code == ExitCode.OK, result.output
    names = [line.split()[0] for line in result.output.splitlines()[1:]]
    assert names == ["other", "proj"]


def test_task_list_shows_only_its_worktrees(
    project: Project,
    runner: CliRunner,
    in_solo_task: Path,
) -> None:
    """Files, plain folders and repos, and symlinks to worktrees are not listed."""
    write_files(in_solo_task, {"notes.txt": "x\n", "plain/file.txt": "x\n"})
    git(in_solo_task, "init", "-q", "repo")
    (in_solo_task / "link").symlink_to(make_worktree(project, "u/test/feat"))
    result = _run(runner, "list")
    assert result.exit_code == ExitCode.OK, result.output
    assert [line.split()[0] for line in result.output.splitlines()[1:]] == ["proj"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads any folder")
def test_task_list_skips_an_unreadable_folder(
    runner: CliRunner,
    in_solo_task: Path,
) -> None:
    """A subfolder git-wt can't read is not one of the task's worktrees."""
    locked = in_solo_task / "locked"
    locked.mkdir(mode=0)
    try:
        result = _run(runner, "list")
    finally:
        locked.chmod(0o755)
    assert result.exit_code == ExitCode.OK, result.output
    assert [line.split()[0] for line in result.output.splitlines()[1:]] == ["proj"]


@pytest.mark.usefixtures("in_task")
def test_task_list_without_worktrees(runner: CliRunner) -> None:
    """An empty task says how to add a repo."""
    result = _run(runner, "list")
    assert result.exit_code == ExitCode.OK, result.output
    assert "No worktrees. Add one with: git-wt task add <repo>" in result.output


def test_task_remove_removes_worktrees_branches_and_folder(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    in_full_task: Path,
    cd_file: Path,
) -> None:
    """Every worktree and branch goes, then the folder; the shell moves up."""
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert not in_full_task.exists()
    for owner in (project, other_project):
        assert BRANCH not in local_branches(owner)
        assert worktree.list_worktrees(owner) == []
    assert Path.cwd() == in_full_task.parent.resolve()
    assert same_path(cd_file.read_text(), in_full_task.parent)


def test_task_remove_deletes_the_branches_of_a_moved_task(
    project: Project,
    runner: CliRunner,
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A renamed task folder still removes the branches git-wt made for it."""
    assert (
        _run(runner, "new", tasks / "fix-login", project.root).exit_code == ExitCode.OK
    )
    moved = tasks / "old"
    (tasks / "fix-login").rename(moved)
    git(moved / "proj", "worktree", "repair")
    monkeypatch.chdir(moved)
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert BRANCH not in local_branches(project)


def test_task_remove_keeps_a_branch_that_existed_before(
    project: Project,
    runner: CliRunner,
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch `task new` checked out, but didn't make, stays."""
    git(project.main, "branch", BRANCH, "origin/main")
    assert (
        _run(runner, "new", tasks / "fix-login", project.root).exit_code == ExitCode.OK
    )
    monkeypatch.chdir(tasks / "fix-login")
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert BRANCH in local_branches(project)


def test_task_add_derives_branches_from_the_folder(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    tasks: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After a rename, a new repo's branch comes from the folder's new name."""
    assert (
        _run(runner, "new", tasks / "fix-login", project.root).exit_code == ExitCode.OK
    )
    moved = tasks / "old"
    (tasks / "fix-login").rename(moved)
    monkeypatch.chdir(moved)
    result = _run(runner, "add", other_project.root)
    assert result.exit_code == ExitCode.OK, result.output
    assert branch_of(moved / "other") == "u/test/old"


def test_task_remove_from_inside_a_worktree(
    runner: CliRunner,
    in_solo_task: Path,
    monkeypatch: pytest.MonkeyPatch,
    cd_file: Path,
) -> None:
    """Run from inside a task's worktree, the shell still ends above the task."""
    inner = in_solo_task / "proj" / "sub"
    inner.mkdir()
    monkeypatch.chdir(inner)
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert not in_solo_task.exists()
    assert Path.cwd() == in_solo_task.parent.resolve()
    assert same_path(cd_file.read_text(), in_solo_task.parent)


def test_task_remove_keeps_a_worktree_with_local_changes(
    runner: CliRunner,
    in_full_task: Path,
) -> None:
    """A worktree that can't be removed stays, with the task folder and task config."""
    (in_full_task / "other" / "new.txt").write_text("x\n")
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.FAILURE
    assert "1 of 2 removal(s) failed: other" in result.output
    assert not (in_full_task / "proj").exists()
    assert (in_full_task / "other").is_dir()
    assert task.task_at(in_full_task) is not None


def test_task_remove_keeps_unpushed_commits(
    project: Project,
    runner: CliRunner,
    in_full_task: Path,
) -> None:
    """A branch with commits on no remote is kept, as `git-wt remove` keeps it."""
    commit_files(in_full_task / "proj", {"a.txt": "a\n"})
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.FAILURE
    assert "commits that are on no remote" in result.output
    assert BRANCH in local_branches(project)


def test_task_remove_force(
    project: Project,
    runner: CliRunner,
    in_full_task: Path,
) -> None:
    """--force removes local changes and unpushed commits too."""
    (in_full_task / "other" / "new.txt").write_text("x\n")
    commit_files(in_full_task / "proj", {"a.txt": "a\n"})
    result = _run(runner, "remove", "--force")
    assert result.exit_code == ExitCode.OK, result.output
    assert not in_full_task.exists()
    assert BRANCH not in local_branches(project)


def test_task_remove_removes_a_worktree_whose_folder_was_deleted(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    in_full_task: Path,
) -> None:
    """A project the task config lists is asked for its worktrees here that are gone."""
    shutil.rmtree(in_full_task / "proj")
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert not in_full_task.exists()
    for owner in (project, other_project):
        assert BRANCH not in local_branches(owner)
        assert worktree.list_worktrees(owner) == []


def test_task_remove_keeps_unpushed_commits_of_a_deleted_worktree(
    project: Project,
    runner: CliRunner,
    in_solo_task: Path,
) -> None:
    """A deleted worktree's branch with commits on no remote needs --force."""
    commit_files(in_solo_task / "proj", {"a.txt": "a\n"})
    shutil.rmtree(in_solo_task / "proj")
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.FAILURE
    assert "commits that are on no remote" in result.output
    assert task.task_at(in_solo_task) is not None
    assert _run(runner, "remove", "--force").exit_code == ExitCode.OK
    assert BRANCH not in local_branches(project)


def test_task_remove_skips_a_listed_project_that_is_gone(
    runner: CliRunner,
    in_solo_task: Path,
    tmp_path: Path,
) -> None:
    """A project the task config lists that git-wt can't open is skipped."""
    found = task.task_at(in_solo_task)
    assert found is not None
    found.record_project(Project(tmp_path / "gone"))
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert not in_solo_task.exists()


def test_task_remove_keeps_a_folder_with_other_files(
    runner: CliRunner,
    in_solo_task: Path,
    cd_file: Path,
) -> None:
    """Files that are not worktrees keep the folder; only the task config goes."""
    write_files(in_solo_task, {"notes.txt": "x\n"})
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert "which still holds: notes.txt" in result.output
    assert [p.name for p in in_solo_task.iterdir()] == ["notes.txt"]
    assert cd_file.read_text() == ""


def test_task_remove_leaves_symlinked_worktrees_alone(
    project: Project,
    runner: CliRunner,
    in_task: Path,
) -> None:
    """A symlink to a worktree elsewhere is not the task's to remove."""
    feat = make_worktree(project, "u/test/feat")
    (in_task / "link").symlink_to(feat)
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert feat.is_dir()
    assert "u/test/feat" in local_branches(project)
    assert "which still holds: link" in result.output


@pytest.mark.usefixtures("in_solo_task")
def test_task_remove_runs_pre_remove_hooks(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """pre_remove runs for each worktree, which is named <topic>/<folder>."""
    log = tmp_path / "log.txt"
    hook = f'echo "$GIT_WT_WORKTREE_NAME" >> "{log}"'
    write_config(project, make_config(pre_remove=[hook]))
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert log.read_text() == "fix-login/proj\n"


def test_task_remove_without_worktrees(runner: CliRunner, in_task: Path) -> None:
    """An empty task folder is removed."""
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert not in_task.exists()


def test_task_remove_keeps_a_moved_task(
    project: Project,
    runner: CliRunner,
    in_solo_task: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checkouts git lists elsewhere keep the task, task config included."""
    moved = in_solo_task.with_name("moved")
    in_solo_task.rename(moved)
    monkeypatch.chdir(moved)
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.FAILURE
    assert "no git-wt managed project lists proj as a worktree here" in result.output
    assert task.task_at(moved) is not None
    assert BRANCH in local_branches(project)


def test_task_remove_keeps_a_worktree_moved_within_the_task(
    project: Project,
    runner: CliRunner,
    in_solo_task: Path,
) -> None:
    """A renamed worktree folder keeps its git entry, so `git worktree repair` works."""
    moved = (in_solo_task / "proj").rename(in_solo_task / "proj-old")
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.FAILURE
    assert (
        "no git-wt managed project lists proj-old as a worktree here" in result.output
    )
    assert BRANCH in local_branches(project)
    git(moved, "worktree", "repair")
    assert branch_of(moved) == BRANCH


def test_task_list_flags_a_moved_task(
    runner: CliRunner,
    in_solo_task: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checkouts git lists elsewhere are named with the fix, and no other advice."""
    moved = in_solo_task.with_name("moved")
    in_solo_task.rename(moved)
    monkeypatch.chdir(moved)
    result = _run(runner, "list")
    assert result.exit_code == ExitCode.OK, result.output
    assert "no git-wt managed project lists proj as a worktree here" in result.output
    assert "git-wt repair" in result.output
    assert "git-wt task add" not in result.output


def test_task_remove_keeps_a_non_git_wt_managed_worktree(
    runner: CliRunner,
    in_solo_task: Path,
    tmp_path: Path,
) -> None:
    """A worktree of a repo outside git-wt keeps the folder like any other file."""
    plain = tmp_path / "plain"
    git(tmp_path, "init", "-q", "plain")
    git(plain, "commit", "-q", "--allow-empty", "-m", "init")
    git(plain, "worktree", "add", "-q", "-b", "side", str(in_solo_task / "side"))
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert "which still holds: side" in result.output
    assert not (in_solo_task / "proj").exists()


def test_task_remove_deletes_a_folder_holding_only_macos_files(
    runner: CliRunner,
    in_solo_task: Path,
) -> None:
    """Files macOS adds on its own don't keep the task folder."""
    (in_solo_task / ".DS_Store").write_bytes(b"")
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert not in_solo_task.exists()


def test_task_new_takes_a_folder_holding_only_macos_files(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A folder Finder made, holding only .DS_Store, counts as empty."""
    folder = tasks / "fix-login"
    folder.mkdir(parents=True)
    (folder / ".DS_Store").write_bytes(b"")
    result = _run(runner, "new", folder, project.root)
    assert result.exit_code == ExitCode.OK, result.output


def test_task_remove_stops_when_a_project_lost_its_layout(
    project: Project,
    runner: CliRunner,
    in_solo_task: Path,
) -> None:
    """A worktree whose project git-wt can't confirm keeps the task and its config."""
    project.worktrees_dir.rmdir()
    result = _run(runner, "remove")
    assert result.exit_code != ExitCode.OK
    assert (in_solo_task / task.TASK_CONFIG).exists()
    assert (in_solo_task / "proj").exists()


def test_task_remove_moves_the_shell_when_a_branch_delete_fails(
    runner: CliRunner,
    in_solo_task: Path,
    monkeypatch: pytest.MonkeyPatch,
    cd_file: Path,
) -> None:
    """A failure after git-wt left the removed worktree still moves the shell."""

    def locked_ref(*_args: object) -> NoReturn:
        msg = "cannot lock ref"
        raise GitWtError(msg)

    monkeypatch.chdir(in_solo_task / "proj")
    monkeypatch.setattr("git_wt.external_clis.git.branch_delete", locked_ref)
    result = _run(runner, "remove")
    assert result.exit_code != ExitCode.OK
    assert same_path(cd_file.read_text(), in_solo_task)


def test_task_remove_keeps_a_task_whose_project_moved(
    project: Project,
    runner: CliRunner,
    in_solo_task: Path,
    tmp_path: Path,
) -> None:
    """A worktree git can't open after its project moved keeps the task."""
    moved = Project(project.root.rename(tmp_path / "moved"))
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.FAILURE
    assert "in the project if the project moved" in result.output
    assert task.task_at(in_solo_task) is not None
    git(moved.main, "worktree", "repair")
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert BRANCH not in local_branches(moved)


def test_task_remove_from_a_worktree_prints_one_cd(
    runner: CliRunner,
    in_solo_task: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the shell integration, one note mentions the folder above the task."""
    monkeypatch.chdir(in_solo_task / "proj")
    result = _run(runner, "remove")
    assert result.exit_code == ExitCode.OK, result.output
    assert result.output.count("still inside") == 1, result.output
    assert "still inside the removed task folder" in result.output


def test_task_remove_moves_the_shell_out_when_interrupted(
    runner: CliRunner,
    in_full_task: Path,
    monkeypatch: pytest.MonkeyPatch,
    cd_file: Path,
) -> None:
    """Ctrl-C after the shell's worktree is gone still moves the shell out of it."""
    monkeypatch.chdir(in_full_task / "other")
    real_remove = worktree.remove

    def stop_at_proj(
        project: Project,
        config: ProjectConfig,
        wt: Worktree,
        removal: RemovalOptions,
    ) -> RemovedWorktree:
        """Remove ``wt`` as usual, but stop with Ctrl-C at ``proj``."""
        if wt.path.name == "proj":
            raise KeyboardInterrupt
        return real_remove(project, config, wt, removal)

    monkeypatch.setattr(worktree, "remove", stop_at_proj)
    result = _run(runner, "remove")
    assert result.exit_code != ExitCode.OK
    assert not (in_full_task / "other").exists()
    assert same_path(cd_file.read_text(), in_full_task)


@pytest.mark.skipif(os.geteuid() == 0, reason="root writes any folder")
def test_task_remove_changes_nothing_when_the_folder_is_not_deletable(
    project: Project,
    runner: CliRunner,
    in_solo_task: Path,
) -> None:
    """A task folder whose parent is read-only fails and stays a task."""
    in_solo_task.parent.chmod(0o555)
    try:
        result = _run(runner, "remove")
    finally:
        in_solo_task.parent.chmod(0o755)
    assert result.exit_code == ExitCode.FAILURE
    assert "is not writable" in result.output
    assert "still holds" not in result.output
    roots = (project.root.resolve(),)
    assert task.task_at(in_solo_task) == Task(in_solo_task.resolve(), roots)


def test_open_task_rolls_back_a_task_config_it_could_not_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task config write that fails goes, with the folders made for it."""
    real_open = Path.open

    def full_disk(path: Path, mode: str) -> NoReturn:
        """Create the file, then fail as a full disk does."""
        real_open(path, mode).close()
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(Path, "open", full_disk)
    with (
        pytest.raises(OSError, match="No space"),
        task.open_task(tmp_path / "a" / "t"),
    ):
        pass
    assert not (tmp_path / "a").exists()


def test_open_task_rolls_back_folders_when_one_cannot_be_made(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A folder that can't be made takes the folders made before it along."""
    real_mkdir = os.mkdir

    def full_disk(path: str | os.PathLike[str], mode: int = 0o777) -> None:
        """Fail to make folder ``b`` once its parent exists; make anything else."""
        if Path(path).name == "b" and Path(path).parent.exists():
            raise OSError(errno.ENOSPC, "No space left on device")
        real_mkdir(path, mode)

    monkeypatch.setattr(os, "mkdir", full_disk)
    with (
        pytest.raises(OSError, match="No space"),
        task.open_task(tmp_path / "a" / "b" / "t"),
    ):
        pass
    assert not (tmp_path / "a").exists()


def test_task_at_skips_folder_if_config_unreadable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task config git-wt can't stat counts as none."""

    def denied(_path: Path) -> NoReturn:
        """Fail as a file in an unreadable folder does."""
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(Path, "is_file", denied)
    assert task.task_at(tmp_path) is None


def test_task_new_normalizes_path_case(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A task folder path is normalized to the case the file system stores.

    ``TASKS/fix-login`` creates the worktree ``tasks/fix-login/proj``.
    """
    tasks.mkdir()
    typed = tasks.with_name(tasks.name.upper()) / "fix-login"
    if not typed.parent.exists():
        pytest.skip("the file system tells case apart")
    result = _run(runner, "new", typed, project.root)
    assert result.exit_code == ExitCode.OK, result.output
    assert worktree.worktree_at_path(project, tasks / "fix-login" / "proj") is not None


def test_task_new_notes_the_folder_it_uses(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """An empty folder that matches the normalized name but for case is used as is."""
    folder = tasks / "Fix-Login"
    folder.mkdir(parents=True)
    if not (tasks / "fix-login").exists():
        pytest.skip("the file system tells case apart")
    result = _run(runner, "new", folder, project.root)
    assert result.exit_code == ExitCode.OK, result.output
    assert "name normalized" not in result.output
    assert sorted(path.name for path in tasks.iterdir()) == ["Fix-Login"]
    assert branch_of(folder / "proj") == "u/test/fix-login"


def test_task_new_normalizes_repo_path_case(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A REPO path is normalized to the case the file system stores.

    ``PROJ`` creates the worktree ``fix-login/proj``.
    """
    typed = project.root.with_name(project.root.name.upper())
    if not typed.exists():
        pytest.skip("the file system tells case apart")
    result = _run(runner, "new", tasks / "fix-login", typed)
    assert result.exit_code == ExitCode.OK, result.output
    assert sorted(p.name for p in (tasks / "fix-login").iterdir()) == [
        task.TASK_CONFIG,
        "proj",
    ]


def test_task_new_refuses_a_branch_checked_out_elsewhere(
    project: Project,
    other_project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A topic branch another worktree holds stops the task before it exists."""
    make_worktree(other_project, BRANCH)
    result = _run(runner, "new", tasks / "fix-login", project.root, other_project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "already checked out" in result.output
    assert not tasks.exists()


def test_task_new_refuses_the_place_of_a_moved_task(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A moved task's old place is refused; the moved worktree keeps its state."""
    folder = tasks / "fix-login"
    assert _run(runner, "new", folder, project.root).exit_code == ExitCode.OK
    write_files(folder / "proj", {"wip.txt": "wip\n"})
    git(folder / "proj", "add", "wip.txt")
    moved = folder.rename(tasks / "fix-login-v1")
    result = _run(runner, "new", folder, project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in result.output
    assert not folder.exists()
    assert git(moved / "proj", "status", "--porcelain") == "A  wip.txt\n"


def test_task_new_shows_both_fixes_for_a_moved_detached_worktree(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """A moved worktree with detached commits gets the repair hint and the save hint."""
    folder = tasks / "fix-login"
    assert _run(runner, "new", folder, project.root).exit_code == ExitCode.OK
    git(folder / "proj", "switch", "-q", "--detach")
    commit_files(folder / "proj", {"a.txt": "a\n"})
    folder.rename(tasks / "fix-login-v1")
    result = _run(runner, "new", folder, project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "git-wt repair" in result.output
    assert "save its detached commits" in result.output
    assert not folder.exists()


def test_task_add_keeps_a_deleted_worktrees_detached_commits(
    project: Project,
    runner: CliRunner,
    in_task: Path,
) -> None:
    """A deleted task worktree with detached commits says how to save them."""
    member = in_task / project.root.name
    git(project.main, "worktree", "add", "-q", "--detach", str(member), "origin/main")
    commit_files(member, {"a.txt": "a\n"})
    shutil.rmtree(member)
    result = _run(runner, "add", project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "detached commits" in result.output


def test_task_new_warns_once_about_an_unknown_config_key(
    project: Project,
    runner: CliRunner,
    tasks: Path,
) -> None:
    """Planning and creating a worktree report a config problem once."""
    write_config(project, "bogus = 1\n" + make_config())
    result = _run(runner, "new", tasks / "fix-login", project.root)
    assert result.exit_code == ExitCode.OK, result.output
    assert result.output.count("unknown key 'bogus'") == 1


def test_task_add_reports_an_empty_folder_at_the_place(
    project: Project,
    runner: CliRunner,
    in_task: Path,
) -> None:
    """An empty folder at a member's place stays, with the command to remove it."""
    (in_task / "proj").mkdir()
    result = _run(runner, "add", project.root)
    assert result.exit_code == ExitCode.FAILURE
    assert "if no git-wt command is using it, remove it: rmdir" in result.output
    assert (in_task / "proj").is_dir()


def test_task_add_makes_the_worktree_folder_before_git_runs(
    project: Project,
    twin: Project,
    runner: CliRunner,
    in_task: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A same-named project's create finds the place taken while git runs."""

    def fetch_while_twin_adds(main: Path) -> None:
        """Fetch, then let ``twin`` try to create its worktree at the same place."""
        fetch(main)
        with pytest.raises(GitWtError, match="worktree path already exists"):
            worktree.create(
                twin,
                ProjectConfig(),
                "fix-login",
                CreationOptions(BranchSourceType.LOCAL, in_task=Task(in_task)),
            )

    monkeypatch.setattr("git_wt.external_clis.git.fetch", fetch_while_twin_adds)
    result = _run(runner, "add", project.root)
    assert result.exit_code == ExitCode.OK, result.output
    assert worktree.worktree_at_path(project, in_task / "proj") is not None
