# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for the git wrappers, against real repositories."""

import subprocess
from pathlib import Path

import pytest

from git_wt import proc
from git_wt.errors import GitError, GitWtError
from git_wt.external_clis import git as git_cli
from git_wt.external_clis.git import StatusCounts
from git_wt.proc import ProcessResult
from git_wt.project import Project
from tests.conftest import (
    commit_files,
    git,
    git_config,
    head_of,
    make_worktree,
    write_files,
)


@pytest.fixture
def worktree(project: Project) -> Path:
    """Return a fresh worktree on its own branch."""
    return make_worktree(project, "u/test/feat")


def test_status_counts_each_kind(worktree: Path) -> None:
    """Staged, modified, and untracked files are counted; ignored files are not."""
    commit_files(worktree, {"a.txt": "a\n", "b.txt": "b\n", "c.txt": "c\n"})
    git(worktree, "mv", "a.txt", "moved.txt")
    write_files(worktree, {"b.txt": "b2\n", "c.txt": "c2\n", "new.txt": "n\n"})
    git(worktree, "add", "c.txt", "new.txt")
    write_files(worktree, {"c.txt": "c3\n", "notes.txt": "x\n", ".env": "SECRET=1\n"})
    expected = StatusCounts(staged=3, modified=2, untracked=1)
    assert git_cli.status_counts(worktree) == expected


def test_submodule_repositories_finds_a_submodules_own_submodules(
    tmp_path: Path,
) -> None:
    """A repository in a submodule repository's modules folder counts too."""
    lib = tmp_path / "modules" / "vendor" / "lib"
    inner = lib / "modules" / "inner"
    for repo in (lib, inner):
        repo.mkdir(parents=True, exist_ok=True)
        git(repo, "init", "-q", "--bare")
    assert git_cli.submodule_repositories(tmp_path) == {
        "vendor/lib": lib,
        "vendor/lib/modules/inner": inner,
    }


def test_has_local_changes_skips_the_stash_header(
    project: Project,
    worktree: Path,
) -> None:
    """A stash entry that status.showStash reports is no local change."""
    write_files(project.main, {"scratch.txt": "x\n"})
    git(project.main, "stash", "-q", "-u")
    git(project.main, "config", "status.showStash", "true")
    assert not git_cli.has_local_changes(worktree)
    write_files(worktree, {"new.txt": "n\n"})
    assert git_cli.has_local_changes(worktree)


@pytest.mark.parametrize(
    ("counts", "text"),
    [
        (StatusCounts(), "clean"),
        (StatusCounts(staged=2, modified=3, untracked=1), "+2 ~3 ?1"),
        (StatusCounts(modified=1), "~1"),
        (StatusCounts(staged=1, untracked=4), "+1 ?4"),
    ],
)
def test_status_counts_text(counts: StatusCounts, text: str) -> None:
    """Only nonzero counts are shown; no changes at all reads clean."""
    assert str(counts) == text


def test_status_counts_a_clean_worktree(worktree: Path) -> None:
    """A worktree with no changes counts nothing."""
    assert git_cli.status_counts(worktree) == StatusCounts()


def test_status_counts_untracked_files_status_hides(worktree: Path) -> None:
    """Untracked files count even when the user's config hides them from status."""
    git(worktree, "config", "status.showUntrackedFiles", "no")
    write_files(worktree, {"notes.txt": "x\n"})
    assert git_cli.status_counts(worktree) == StatusCounts(untracked=1)


def test_status_counts_a_conflict_as_modified(worktree: Path) -> None:
    """A file left conflicted by a merge counts as modified."""
    commit_files(worktree, {"f.txt": "base\n"})
    git(worktree, "checkout", "-q", "-b", "side")
    commit_files(worktree, {"f.txt": "side\n"})
    git(worktree, "checkout", "-q", "u/test/feat")
    commit_files(worktree, {"f.txt": "ours\n"})
    with pytest.raises(subprocess.CalledProcessError):
        git(worktree, "merge", "-q", "side")
    assert git_cli.status_counts(worktree) == StatusCounts(modified=1)


def test_status_counts_each_odd_file_name_once(worktree: Path) -> None:
    """A newline or U+2028 in a file name never splits it into two entries."""
    git(worktree, "config", "core.quotePath", "false")
    line_separator = chr(0x2028)
    write_files(worktree, {"a\n? b": "x\n", f"x{line_separator}? y": "x\n"})
    assert git_cli.status_counts(worktree) == StatusCounts(untracked=2)


def test_status_counts_timeout_is_a_git_error(
    worktree: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A git command that runs out of time fails like any other git command."""

    def timed_out(*_args: object, **_kwargs: object) -> ProcessResult:
        msg = "git status timed out after 0.5s"
        raise GitWtError(msg)

    monkeypatch.setattr(proc, "run", timed_out)
    with pytest.raises(GitError, match="timed out"):
        git_cli.status_counts(worktree, timeout=0.5)


def test_unpushed_commits_stop_at_kept_commits(
    project: Project,
    worktree: Path,
) -> None:
    """Commits in a kept commit count as pushed; a kept commit may be gone."""
    commit_files(worktree, {"a.txt": "a\n"})
    tip = git(worktree, "rev-parse", "HEAD").strip()
    assert git_cli.has_unpushed_commits(project.main, "u/test/feat")
    assert git_cli.has_unpushed_commits(project.main, "u/test/feat", "0" * 40)
    assert not git_cli.has_unpushed_commits(project.main, "u/test/feat", tip)


def test_fetch_commit_from_takes_a_commit_below_a_tip(tmp_path: Path) -> None:
    """A commit no ref points at comes, even where protocol.version asks for 0."""
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "-q", "-b", "main")
    commit_files(source, {"a.txt": "a\n"})
    below = head_of(source)
    commit_files(source, {"b.txt": "b\n"})
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "protocol.version", "0")
    git_cli.fetch_commit_from(repo, source, below)
    assert git(repo, "cat-file", "-t", below).strip() == "commit"


def test_branch_delete_drops_the_records_of_a_branch(project: Project) -> None:
    """Deleting a branch deletes the keys git-wt wrote into its config section."""
    git(project.main, "branch", "pr/a/pr-1", "origin/main")
    url = "https://github.com/o/r/pull/1"
    git_cli.config_set(project.main, "branch.pr/a/pr-1.git-wt-pr-url", url)
    git_cli.branch_delete(project.main, "pr/a/pr-1")
    assert "git-wt-pr-url" not in git_config(project)


def test_submodule_entries_ignores_gitlink_substrings_in_regular_paths(
    worktree: Path,
    tmp_path: Path,
) -> None:
    """A regular file name shaped like a gitlink record is never treated as one."""
    sub = tmp_path / "sub"
    sub.mkdir()
    git(sub, "init", "-q", "-b", "main")
    commit_files(sub, {"s.txt": "s\n"})
    sha = head_of(sub)
    fake_name = f"160000 {sha} 0\tfake"
    commit_files(worktree, {fake_name: "not a submodule\n"})
    git(
        worktree,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(sub),
        "vendor/lib",
    )
    git(worktree, "commit", "-q", "-m", "add submodule")
    assert git_cli.submodule_entry_paths(worktree) == ["vendor/lib"]
    assert git_cli.submodule_commits(worktree, ["vendor/lib"]) == {"vendor/lib": sha}
    assert git_cli.submodule_commits(worktree, [fake_name]) == {}


def test_remote_branch_refs_handles_slash_prefixed_remotes(
    project: Project,
    tmp_path: Path,
) -> None:
    """Remotes whose names share a slash prefix never double-match or emit HEAD."""
    mirror = tmp_path / "mirror.git"
    git(tmp_path, "init", "-q", "--bare", str(mirror))
    git(project.main, "remote", "add", "corp", str(mirror))
    git(project.main, "config", "remote.corp/mirror.url", str(mirror))
    git(
        project.main,
        "config",
        "remote.corp/mirror.fetch",
        "+refs/heads/*:refs/remotes/corp/mirror/*",
    )
    git(project.main, "push", "-q", "corp/mirror", "HEAD:refs/heads/team/feat")
    git(project.main, "fetch", "-q", "--all")
    git(
        project.main,
        "symbolic-ref",
        "refs/remotes/corp/mirror/HEAD",
        "refs/remotes/corp/mirror/team/feat",
    )
    pairs = git_cli.remote_branch_refs(project.main)
    assert ("corp/mirror", "team/feat") in pairs
    assert ("corp", "mirror/team/feat") not in pairs
    assert ("corp", "mirror/HEAD") not in pairs


def test_origin_url_returns_none_without_origin(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Removing origin makes origin_url return None, including on exit-128 git."""
    assert git_cli.origin_url(project.main) is not None
    real_run = proc.run

    def get_url_exits_128(
        argv: list[str],
        *,
        cwd: Path,
        stream_stderr: bool = False,
        timeout: float | None = None,
    ) -> ProcessResult:
        if argv[1:] == ["remote", "get-url", "origin"]:
            return ProcessResult(128, "", "fatal: No such remote 'origin'\n")
        return real_run(argv, cwd=cwd, stream_stderr=stream_stderr, timeout=timeout)

    monkeypatch.setattr(proc, "run", get_url_exits_128)
    with pytest.raises(GitError, match="git remote get-url origin"):
        git_cli.origin_url(project.main)
    git(project.main, "remote", "remove", "origin")
    assert git_cli.origin_url(project.main) is None


def test_submodule_paths_skips_unsafe_names(worktree: Path) -> None:
    """Empty, dot, traversal, backslash, and control submodule names are ignored."""
    (worktree / ".gitmodules").write_text(
        '[submodule ""]\n\tpath = empty\n'
        '[submodule "."]\n\tpath = dot\n'
        '[submodule ".."]\n\tpath = up\n'
        '[submodule "a/../b"]\n\tpath = climb\n'
        '[submodule "a\\\\b"]\n\tpath = back\n'
        '[submodule "a\tb"]\n\tpath = ctrl\n'
        '[submodule "lib=v2"]\n\tpath = vendor/lib\n',
    )
    assert git_cli.submodule_paths(worktree) == {"lib=v2": "vendor/lib"}


def test_unpushed_queries_and_head_handle_unborn_head(tmp_path: Path) -> None:
    """Unborn HEAD checks other branches safely; corrupt detached HEAD raises."""
    repo = tmp_path / "empty"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    assert git_cli.head(repo) == (None, "main")
    assert not git_cli.has_unpushed_work(repo)
    assert git_cli.unpushed_tips(repo, include_tags=True) == set()

    # An unborn HEAD must still detect unpushed commits on other local branches.
    commit_files(repo, {"a.txt": "a\n"})
    tip = head_of(repo)
    git(repo, "switch", "-q", "--orphan", "scratch")
    assert git_cli.head(repo) == (None, "scratch")
    assert git_cli.has_unpushed_work(repo)
    assert git_cli.unpushed_tips(repo, include_tags=True) == {tip}

    # A corrupt detached HEAD (missing object) must fail closed with GitError.
    (repo / ".git" / "HEAD").write_text("0" * 40 + "\n")
    with pytest.raises(GitError):
        git_cli.head(repo)
    with pytest.raises(GitError):
        git_cli.has_unpushed_work(repo)
    with pytest.raises(GitError):
        git_cli.unpushed_tips(repo, include_tags=True)
