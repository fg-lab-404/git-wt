# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for the code-agent hook adapters, run as real subprocesses to check stdout."""

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from git_wt.project import Project
from tests.conftest import (
    FORK_PR_BRANCH,
    SUBMODULE,
    SubmoduleRepo,
    branch_of,
    commit_files,
    commit_on_side_branch,
    head_of,
    local_branches,
    make_agent_worktree,
    make_config,
    publish_pull_request,
    push_files,
    same_path,
    upstream_of,
    write_config,
)


def run_hook(event: str, stdin: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Invoke ``git-wt hook <event>`` with ``stdin`` as its payload."""
    return subprocess.run(  # noqa: S603
        [sys.executable, "-m", "git_wt", "hook", event],
        input=stdin,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def create_payload(cwd: Path, name: str) -> str:
    """Build a WorktreeCreate payload as Claude Code sends it."""
    payload = {
        "session_id": "abc123",
        "transcript_path": "/nowhere/abc123.jsonl",
        "cwd": str(cwd),
        "hook_event_name": "WorktreeCreate",
        "name": name,
        "permission_mode": "default",
    }
    return json.dumps(payload)


def create_from_main(project: Project, name: str) -> subprocess.CompletedProcess[str]:
    """Run ``worktree-create`` for ``name`` with main/ as Claude Code's cwd."""
    return run_hook("worktree-create", create_payload(project.main, name), project.main)


def remove_payload(worktree_path: Path, name: str) -> str:
    """Build a WorktreeRemove payload as Claude Code sends it."""
    payload = {
        "session_id": "abc123",
        "transcript_path": "/nowhere/abc123.jsonl",
        "cwd": str(worktree_path),
        "hook_event_name": "WorktreeRemove",
        "name": name,
        "worktree_path": str(worktree_path),
        "permission_mode": "default",
    }
    return json.dumps(payload)


def test_worktree_create_prints_only_the_path(project: Project) -> None:
    """Stdout is exactly the absolute worktree path; everything else lands on stderr."""
    hooks = ["printf 'noise on %s\\n' stdout", "printf 'noise on %s\\n' stderr >&2"]
    write_config(project, make_config(post_create=hooks))
    result = create_from_main(project, "feature-auth")
    assert result.returncode == 0, result.stderr
    expected = project.worktree_path("u/test/feature-auth")
    assert result.stdout == f"{expected}\n"
    assert "noise on stdout" in result.stderr
    assert "noise on stderr" in result.stderr
    assert "post_create hooks complete" in result.stderr
    assert branch_of(expected) == "u/test/feature-auth"


def test_worktree_create_refuses_an_existing_name(project: Project) -> None:
    """A name that already has a worktree fails, and that worktree stays."""
    first = create_from_main(project, "again")
    second = create_from_main(project, "again")
    assert first.returncode == 0, first.stderr
    assert second.returncode == 1
    assert second.stdout == ""
    assert "already exists" in second.stderr
    assert Path(first.stdout.strip()).is_dir()


def test_worktree_create_from_inside_a_worktree(project: Project) -> None:
    """The project root is found when Claude Code's cwd is another worktree."""
    first = create_from_main(project, "one")
    inside = Path(first.stdout.strip())
    second = run_hook("worktree-create", create_payload(inside, "two"), inside)
    assert second.returncode == 0, second.stderr
    assert second.stdout == f"{project.worktree_path('u/test/two')}\n"


def test_worktree_create_outside_project(tmp_path: Path) -> None:
    """Outside a project the hook exits 1 with nothing on stdout."""
    result = run_hook("worktree-create", create_payload(tmp_path, "x"), tmp_path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "Not a git-wt managed project" in result.stderr


@pytest.mark.parametrize("raw", ["not json", "[]", '{"cwd": "/x"}', '{"name": "x"}'])
def test_worktree_create_rejects_bad_payload(project: Project, raw: str) -> None:
    """Malformed or incomplete payloads exit 1 with nothing on stdout."""
    result = run_hook("worktree-create", raw, project.main)
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("Error: ")


def test_worktree_create_hook_failure_exits_1(project: Project) -> None:
    """A failing post_create hook exits 1, prints nothing on stdout, and rolls back."""
    write_config(project, make_config(post_create=["exit 7"]))
    result = create_from_main(project, "feature-auth")
    assert result.returncode == 1
    assert result.stdout == ""
    assert "exited 7" in result.stderr
    assert not project.worktree_path("u/test/feature-auth").exists()
    assert "u/test/feature-auth" not in local_branches(project)


def test_worktree_setup_copies_files_and_runs_post_create(
    project: Project,
    tmp_path: Path,
) -> None:
    """Manifest files land in the agent's worktree and post_create runs there."""
    hook = 'echo "$GIT_WT_WORKTREE" > ran.txt; echo noise'
    write_config(project, make_config(copy=[".env"], post_create=[hook]))
    (project.main / ".env").write_text("SECRET=1\n")
    path = make_agent_worktree(project, tmp_path)
    (path / "sub").mkdir()
    result = run_hook("worktree-setup", "", path / "sub")
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "noise" in result.stderr
    assert (path / ".env").read_text() == "SECRET=1\n"
    assert same_path((path / "ran.txt").read_text().strip(), path)


def test_worktree_create_checks_out_submodules_and_prints_only_the_path(
    project: Project,
    submodule: SubmoduleRepo,
) -> None:
    """The submodule lands on the new branch; its progress stays off stdout."""
    result = create_from_main(project, "with-lib")
    assert result.returncode == 0, result.stderr
    expected = project.worktree_path("u/test/with-lib")
    assert result.stdout == f"{expected}\n"
    assert f"Checked out submodule {SUBMODULE}" in result.stderr
    lib = expected / SUBMODULE
    assert head_of(lib) == submodule.first
    assert branch_of(lib) == "u/test/with-lib"


def test_worktree_setup_checks_out_a_detached_worktrees_submodule_detached(
    project: Project,
    submodule: SubmoduleRepo,
    tmp_path: Path,
) -> None:
    """An agent's detached worktree gets its submodule detached at the commit."""
    path = make_agent_worktree(project, tmp_path)
    result = run_hook("worktree-setup", "", path)
    assert result.returncode == 0, result.stderr
    lib = path / SUBMODULE
    assert head_of(lib) == submodule.first
    assert branch_of(lib) == "HEAD"


def test_worktree_setup_failure_keeps_worktree(
    project: Project,
    tmp_path: Path,
) -> None:
    """A failing post_create hook exits 1 and leaves the agent's worktree in place."""
    write_config(project, make_config(post_create=["exit 4"]))
    path = make_agent_worktree(project, tmp_path)
    result = run_hook("worktree-setup", "", path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "exited 4" in result.stderr
    assert path.is_dir()


def test_worktree_setup_refuses_main(project: Project) -> None:
    """main/ is never set up as if it were an agent's worktree."""
    result = run_hook("worktree-setup", "", project.main)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "is not a worktree" in result.stderr


def test_worktree_remove(project: Project) -> None:
    """The created worktree and its branch go; pre_remove output lands on stderr."""
    write_config(project, make_config(pre_remove=["echo bye"]))
    created = create_from_main(project, "feature-auth")
    path = Path(created.stdout.strip())
    (path / "untracked.txt").write_text("dirty")
    result = run_hook("worktree-remove", remove_payload(path, "feature-auth"), path)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""
    assert "bye" in result.stderr
    assert not path.exists()
    assert "u/test/feature-auth" not in local_branches(project)


def test_worktree_remove_unknown_path(project: Project) -> None:
    """A path git does not know as a worktree is refused."""
    stray = project.worktrees_dir / "stray"
    stray.mkdir()
    result = run_hook("worktree-remove", remove_payload(stray, "stray"), project.main)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "is not a worktree" in result.stderr
    assert stray.exists()


def test_worktree_remove_keeps_unpushed_work(project: Project) -> None:
    """Commits on no remote make the hook fail, so Claude Code keeps the worktree."""
    created = create_from_main(project, "feature-auth")
    path = Path(created.stdout.strip())
    commit_files(path, {"work.txt": "work\n"})
    result = run_hook("worktree-remove", remove_payload(path, "feature-auth"), path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "commits that are on no remote" in result.stderr
    assert path.exists()
    assert "u/test/feature-auth" in local_branches(project)


@pytest.mark.usefixtures("submodule")
def test_worktree_remove_keeps_submodule_commits(project: Project) -> None:
    """A submodule commit on no remote makes the hook fail; the worktree stays."""
    created = create_from_main(project, "with-lib")
    path = Path(created.stdout.strip())
    lib = path / SUBMODULE
    commit_on_side_branch(lib)
    result = run_hook("worktree-remove", remove_payload(path, "with-lib"), path)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "has commits that are on no remote" in result.stderr
    assert lib.is_dir()


def test_worktree_remove_keeps_detached_commits(
    project: Project,
    tmp_path: Path,
) -> None:
    """Commits on a detached HEAD that no branch or remote has keep the worktree."""
    path = make_agent_worktree(project, tmp_path)
    commit_files(path, {"work.txt": "work\n"})
    result = run_hook("worktree-remove", remove_payload(path, "wt"), project.main)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "detached commits" in result.stderr
    assert path.exists()


def test_sigterm_during_create_rolls_back(project: Project) -> None:
    """A create killed with SIGTERM (as a hook timeout does) leaves nothing behind."""
    started = project.main / "hook-started"
    sleeper = project.main / "sleeper.pid"
    hook = f'sleep 60 & echo $! > "{sleeper}"; touch "{started}"; wait'
    write_config(project, make_config(post_create=[hook]))
    child = subprocess.Popen(
        [sys.executable, "-m", "git_wt", "hook", "worktree-create"],
        cwd=project.main,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert child.stdin is not None
    child.stdin.write(create_payload(project.main, "feature-auth"))
    child.stdin.close()
    path = project.worktree_path("u/test/feature-auth")
    deadline = time.monotonic() + 30
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    child.send_signal(signal.SIGTERM)
    child.wait(timeout=30)
    assert child.returncode == 128 + signal.SIGTERM
    assert not path.exists()
    assert "u/test/feature-auth" not in local_branches(project)
    with pytest.raises(ProcessLookupError):
        os.kill(int(sleeper.read_text()), 0)


def test_ignored_sighup_stays_ignored(project: Project) -> None:
    """Under nohup (SIGHUP ignored) a hangup does not stop a create."""
    started = project.main / "hook-started"
    write_config(project, make_config(post_create=[f'touch "{started}"; sleep 2']))
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import runpy, signal; signal.signal(signal.SIGHUP, signal.SIG_IGN); "
                "runpy.run_module('git_wt', run_name='__main__')"
            ),
            "hook",
            "worktree-create",
        ],
        cwd=project.main,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert child.stdin is not None
    child.stdin.write(create_payload(project.main, "feature-auth"))
    child.stdin.close()
    deadline = time.monotonic() + 30
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    child.send_signal(signal.SIGHUP)
    child.wait(timeout=30)
    assert child.returncode == 0
    assert project.worktree_path("u/test/feature-auth").is_dir()


def test_second_sighup_during_create_still_rolls_back(project: Project) -> None:
    """Two hangups in a row (as zsh sends when its window closes) leave no worktree."""
    started = project.main / "hook-started"
    hook = f'touch "{started}"; sleep 60'
    write_config(project, make_config(post_create=[hook]))
    child = subprocess.Popen(
        [sys.executable, "-m", "git_wt", "hook", "worktree-create"],
        cwd=project.main,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert child.stdin is not None
    child.stdin.write(create_payload(project.main, "feature-auth"))
    child.stdin.close()
    deadline = time.monotonic() + 30
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    child.send_signal(signal.SIGHUP)
    time.sleep(0.005)
    child.send_signal(signal.SIGHUP)
    child.wait(timeout=30)
    assert child.returncode == 128 + signal.SIGHUP
    assert not project.worktree_path("u/test/feature-auth").exists()
    assert "u/test/feature-auth" not in local_branches(project)


def test_worktree_create_tracks_a_remote_branch(
    project: Project,
    origin: Path,
) -> None:
    """The hook takes a branch a remote has without a flag, as --remote would."""
    push_files(origin, {"x.txt": "x\n"}, branch="u/test/remote-work")
    result = create_from_main(project, "remote-work")
    assert result.returncode == 0, result.stderr
    path = project.worktree_path("u/test/remote-work")
    assert upstream_of(path) == "origin/u/test/remote-work"


@pytest.mark.usefixtures("pr_gh")
def test_worktree_create_checks_out_a_pull_request(
    project: Project,
    origin: Path,
) -> None:
    """``claude --worktree pr-7`` gets PR 7's worktree; gh's stdout goes to stderr."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    result = create_from_main(project, "pr-7")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"{project.worktree_path(FORK_PR_BRANCH)}\n"
    assert "set up to track the pull request" in result.stderr


@pytest.mark.usefixtures("pr_gh")
def test_sigterm_during_a_pull_request_checkout_rolls_back(
    project: Project,
    origin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A create killed while gh runs stops gh's processes and leaves nothing behind."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    sleeper = tmp_path / "sleeper.pid"
    monkeypatch.setenv("FAKE_GH_HANG", str(sleeper))
    child = subprocess.Popen(
        [sys.executable, "-m", "git_wt", "hook", "worktree-create"],
        cwd=project.main,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    assert child.stdin is not None
    child.stdin.write(create_payload(project.main, "pr-7"))
    child.stdin.close()
    deadline = time.monotonic() + 30
    while not (sleeper.exists() and sleeper.read_text().strip()):
        assert time.monotonic() < deadline, "gh never started"
        time.sleep(0.05)
    child.send_signal(signal.SIGTERM)
    child.wait(timeout=30)
    assert child.returncode == 128 + signal.SIGTERM
    assert not project.worktree_path(FORK_PR_BRANCH).exists()
    assert FORK_PR_BRANCH not in local_branches(project)
    with pytest.raises(ProcessLookupError):
        os.kill(int(sleeper.read_text()), 0)


@pytest.mark.usefixtures("pr_gh")
def test_worktree_create_skips_a_forks_hooks(project: Project, origin: Path) -> None:
    """``claude --worktree`` can't be asked, so a fork's post_create hooks don't run."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    write_config(project, make_config(post_create=["touch ran"]))
    result = create_from_main(project, "pr-7")
    assert result.returncode == 0, result.stderr
    path = project.worktree_path(FORK_PR_BRANCH)
    assert result.stdout == f"{path}\n"
    assert "skipped your post_create hooks" in result.stderr
    assert not (path / "ran").exists()
