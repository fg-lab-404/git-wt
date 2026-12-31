# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Thin wrappers over the git commands git-wt relies on."""

import functools
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import override

from git_wt import proc
from git_wt.errors import GitError, GitWtError
from git_wt.proc import ProcessResult


@dataclass(frozen=True)
class GitWorktreeEntry:
    """One entry of ``git worktree list --porcelain``.

    Attributes:
        path: The worktree's folder.
        branch: The branch checked out there; ``None`` when HEAD is detached.
        head: The commit HEAD points at.
        locked: Whether ``git worktree lock`` locked it.

    """

    path: Path
    branch: str | None
    head: str | None = None
    locked: bool = False


@dataclass(frozen=True)
class StatusCounts:
    """How many files in a worktree are staged, modified, or untracked."""

    staged: int = 0
    modified: int = 0
    untracked: int = 0

    @override
    def __str__(self) -> str:
        """Return the nonzero counts as ``+staged ~modified ?untracked``, or ``clean``.

        - ``staged=2, modified=3, untracked=1`` -> ``+2 ~3 ?1``
        - ``modified=1`` -> ``~1``
        - no counts -> ``clean``
        """
        marked = (("+", self.staged), ("~", self.modified), ("?", self.untracked))
        return " ".join(f"{mark}{count}" for mark, count in marked if count) or "clean"


@functools.cache
def git_path() -> str:
    """Return the absolute path of the git executable."""
    return proc.executable("git", "git not found on PATH")


def _git_run(
    cwd: Path,
    *args: str,
    check: bool = True,
    stream_stderr: bool = False,
    timeout: float | None = None,
) -> ProcessResult:
    """Run ``git <args>`` in ``cwd``; raise ``GitError`` on failure when ``check``.

    Running out of ``timeout`` raises ``GitError`` whatever ``check`` says.
    """
    argv = [git_path(), *args]
    try:
        result = proc.run(argv, cwd=cwd, stream_stderr=stream_stderr, timeout=timeout)
    except GitWtError as exc:
        raise GitError(str(exc)) from exc
    if check and result.returncode != 0:
        raise GitError(proc.failure(f"git {' '.join(args)}", result))
    return result


def _pairs(text: str) -> dict[str, str]:
    lines = (line.partition(" ") for line in text.splitlines())
    return {key: value for key, _, value in lines}


def version() -> str:
    """Return the output of ``git --version``."""
    return _git_run(Path.cwd(), "--version").stdout.strip()


RELATIVE_WORKTREES_MIN_VERSION = (2, 48)


def _parse_version(text: str) -> tuple[int, int]:
    """Extract ``(major, minor)`` from ``git --version`` output, or ``(0, 0)``."""
    match = re.search(r"(\d+)\.(\d+)", text)
    if match is None:
        return (0, 0)
    return (int(match[1]), int(match[2]))


def supports_relative_worktrees() -> bool:
    """Return whether git supports ``worktree.useRelativePaths`` (Git 2.48+)."""
    return _parse_version(version()) >= RELATIVE_WORKTREES_MIN_VERSION


def clone(url: str, dest: Path) -> None:
    """Clone ``url`` into ``dest``; git's progress output streams to stderr.

    A relative ``url`` is read from the working directory, as ``git clone`` does.
    """
    _git_run(Path.cwd(), "clone", "--", url, str(dest), stream_stderr=True)


def fetch(main: Path, *refs: str) -> None:
    """Fetch from origin; git's progress streams to stderr.

    Examples:
        fetch(main)                    -> every branch origin has
        fetch(main, "<sha>:refs/x/1")  -> just that commit, into refs/x/1

    """
    _git_run(main, "fetch", "origin", *refs, stream_stderr=True)


def fetch_all(main: Path) -> bool:
    """Fetch every remote; return whether each fetch worked.

    git's progress output and its error for each remote that failed stream to
    stderr, and the other remotes are still fetched.
    """
    result = _git_run(main, "fetch", "--all", check=False, stream_stderr=True)
    return result.returncode == 0


def fetch_commit_from(repo: Path, source: Path, commit: str) -> None:
    """Copy ``commit`` and its history from the repository at ``source`` into ``repo``.

    ``commit`` may be any commit that a branch or tag of ``source`` reaches, even
    one no ref points at. ``repo`` gets the objects only: no branch or tag.

    Example:
        source has A <- B <- C, with branch main at C
        fetch_commit_from(repo, source, B) -> repo has A and B, but no C and no main

    """
    args = ["fetch", "--quiet", "--no-tags", str(source), commit]
    # Only protocol v2 serves a commit id that no ref points at.
    _git_run(repo, "-c", "protocol.version=2", *args)


def head(checkout: Path) -> tuple[str | None, str | None]:
    """Return the commit HEAD points at in ``checkout``, and its branch if any.

    Returns ``(None, branch)`` when HEAD points at an unborn branch.
    """
    args = ["rev-parse", "HEAD^{commit}", "--symbolic-full-name", "HEAD"]
    result = _git_run(checkout, *args, check=False)
    if result.returncode == 0:
        commit, ref = result.stdout.split()
        return commit, ref.removeprefix("refs/heads/") if ref != "HEAD" else None
    unborn = _git_run(checkout, "symbolic-ref", "-q", "HEAD", check=False)
    if unborn.returncode == 0:
        return None, unborn.stdout.strip().removeprefix("refs/heads/") or None
    raise GitError(proc.failure(f"git {' '.join(args)}", result))


SET_HEAD_HINT = "run: git remote set-head origin --auto"


def remote_set_head_auto(main: Path) -> None:
    """Point ``origin/HEAD`` at the remote's current default branch."""
    _git_run(main, "remote", "set-head", "origin", "--auto")


def origin_head_problem(main: Path) -> str | None:
    """Return why ``origin/HEAD`` names no branch, or ``None`` when it does."""
    head = origin_head(main)
    if head is None:
        return "origin/HEAD is not set"
    if not ref_exists(main, head):
        return f"origin/HEAD points at {head}, which does not exist"
    return None


def origin_head(main: Path) -> str | None:
    """Return the ref ``origin/HEAD`` points at, or ``None`` when it is unset."""
    result = _git_run(
        main,
        "symbolic-ref",
        "-q",
        "refs/remotes/origin/HEAD",
        check=False,
    )
    return result.stdout.strip() or None


def common_dir(cwd: Path) -> Path | None:
    """Return the git directory every worktree of ``cwd``'s repository shares.

    ``None`` when ``cwd`` is not inside a repository.
    """
    result = _git_run(cwd, "rev-parse", "--git-common-dir", check=False)
    if result.returncode != 0:
        return None
    return (cwd / result.stdout.strip()).resolve()


def toplevel(cwd: Path) -> Path:
    """Return the root of the working tree that contains ``cwd``."""
    return Path(_git_run(cwd, "rev-parse", "--show-toplevel").stdout.strip())


def remotes(main: Path) -> list[str]:
    """Return the configured remote names."""
    return _git_run(main, "remote").stdout.split()


def ref_exists(main: Path, ref: str) -> bool:
    """Return whether ``ref`` resolves to an object."""
    return (
        _git_run(main, "rev-parse", "--verify", "--quiet", ref, check=False).returncode
        == 0
    )


def branch_exists_local(main: Path, branch: str) -> bool:
    """Return whether ``refs/heads/<branch>`` exists."""
    return branch_tip(main, branch) is not None


def branch_tip(main: Path, branch: str) -> str | None:
    """Return the commit ``branch`` points at, or ``None`` when it does not exist."""
    ref = f"refs/heads/{branch}"
    result = _git_run(main, "rev-parse", "--verify", "--quiet", ref, check=False)
    return result.stdout.strip() or None


def pull_ff_only(checkout: Path) -> None:
    """Fast-forward ``checkout``'s branch to its upstream; progress streams to stderr.

    Raises:
        GitError: If the branch has diverged or has no upstream.

    """
    _git_run(checkout, "pull", "--ff-only", stream_stderr=True)


def remote_branch_names(main: Path) -> set[str]:
    """Return the branch names that some remote-tracking ref holds (one subprocess)."""
    fmt = "--format=%(refname:lstrip=3)"
    return set(_git_run(main, "for-each-ref", fmt, "refs/remotes/").stdout.split())


def branch_tips(main: Path) -> dict[str, str]:
    """Return every local branch and the commit it points at (one subprocess)."""
    fmt = "--format=%(refname:lstrip=2) %(objectname)"
    output = _git_run(main, "for-each-ref", fmt, "refs/heads/").stdout
    return dict(line.rsplit(" ", 1) for line in output.splitlines() if line)


def has_unpushed_commits(main: Path, branch: str, *kept: str) -> bool:
    """Return whether ``branch`` has commits that no remote-tracking ref contains.

    Commits in one of the ``kept`` commits count as pushed too; a ``kept`` commit
    that no longer exists is skipped.
    """
    skip_missing = ["--ignore-missing"] if kept else []
    args = ["rev-list", "-n1", *skip_missing, f"refs/heads/{branch}", "--not"]
    args += ["--remotes", *kept, "--"]
    return bool(_git_run(main, *args).stdout.strip())


def has_unreferenced_commits(main: Path, commit: str) -> bool:
    """Return whether ``commit`` has commits no branch or remote contains."""
    args = ["rev-list", "-n1", commit, "--not", "--branches", "--remotes", "--"]
    return bool(_git_run(main, *args).stdout.strip())


def unpushed_tips(
    repo: Path,
    *,
    repo_is_git_dir: bool = False,
    include_tags: bool = False,
    kept_ref_globs: Sequence[str] = (),
) -> set[str]:
    """Return the newest commits not on any remote, from HEAD, branches, and stashes.

    With ``include_tags``, tags count too. Refs matching ``kept_ref_globs`` count
    as kept alongside ``--remotes``. Every other unpushed commit is an ancestor
    of one of these commits, so checking whether another repo holds them checks
    the whole unpushed history. ``repo`` is a checkout, or with
    ``repo_is_git_dir`` a git directory whose checkout may be gone.

    Examples:
        main at C, origin/main at B (B <- C)                -> {C}
        main and origin/main both at C                      -> set()
        main and origin/main at C, tag t at D (C <- D)      -> set()
        the same, include_tags                              -> {D}

    """
    git_dir_args, revs = _unpushed_query_args(repo, repo_is_git_dir=repo_is_git_dir)
    if include_tags:
        revs.append("--tags")
    kept = [f"--glob={pattern}" for pattern in kept_ref_globs]
    args = [*git_dir_args, "rev-list", "--parents", *revs, "--not", "--remotes", *kept]
    commits: set[str] = set()
    parents: set[str] = set()
    # Each line is "<commit> <parent>...", newest first.
    for line in _git_run(repo, *args, "--").stdout.splitlines():
        commit, *commit_parents = line.split()
        commits.add(commit)
        parents.update(commit_parents)
    return commits - parents


def has_unpushed_work(
    repo: Path,
    *,
    repo_is_git_dir: bool = False,
    kept_ref_globs: Sequence[str] = (),
) -> bool:
    """Return whether HEAD, any local branch, or any stash has unpushed commits.

    Refs matching ``kept_ref_globs`` count as kept alongside ``--remotes``.
    ``repo`` is a checkout, or with ``repo_is_git_dir`` a git directory whose
    checkout may be gone.
    """
    git_dir_args, revs = _unpushed_query_args(repo, repo_is_git_dir=repo_is_git_dir)
    kept = [f"--glob={pattern}" for pattern in kept_ref_globs]
    args = [*git_dir_args, "rev-list", "-n1", *revs, "--not", "--remotes", *kept, "--"]
    return bool(_git_run(repo, *args).stdout.strip())


def _unpushed_query_args(
    repo: Path,
    *,
    repo_is_git_dir: bool,
) -> tuple[tuple[str, ...], list[str]]:
    """Return ``(git_dir_args, revs)`` for unpushed-commit queries on ``repo``."""
    # Runs git on the repository folder itself when its checkout may be gone;
    # --work-tree=. is there because `git stash` refuses to run without a work tree.
    git_dir_args = ("--git-dir=.", "--work-tree=.") if repo_is_git_dir else ()
    stashes = _git_run(repo, *git_dir_args, "stash", "list", "--format=%H").stdout
    # Omits literal HEAD only when HEAD is genuinely an unborn symbolic ref;
    # a corrupt detached HEAD stays in revs so `git rev-list` fails closed.
    has_head = (
        _git_run(
            repo,
            *git_dir_args,
            "rev-parse",
            "--verify",
            "--quiet",
            "HEAD^{commit}",
            check=False,
        ).returncode
        == 0
    )
    unborn_head = (
        not has_head
        and _git_run(
            repo,
            *git_dir_args,
            "symbolic-ref",
            "-q",
            "HEAD",
            check=False,
        ).returncode
        == 0
    )
    revs = [] if unborn_head else ["HEAD"]
    revs += ["--branches", *stashes.split()]
    return git_dir_args, revs


def has_local_changes(worktree: Path) -> bool:
    """Return whether ``worktree`` has staged, modified, or untracked files.

    Changes inside a submodule count, whatever its ``ignore`` setting says. A
    submodule checked out at another commit than the one the worktree pins it to,
    and changed in no other way, does not count:
    ``validate_submodules_with_unpushed_commits`` checks its commits.
    """
    args = [
        "--no-optional-locks",
        "status",
        "--porcelain=v2",
        "--untracked-files=normal",
        "--ignore-submodules=none",
    ]
    # These status lines are a change ("..." elides fields):
    #   1 .M N... ... README.md   edited file
    #   ? notes.txt               untracked file
    #   1 M. SC.. ... lib         submodule commit change, staged
    #   1 .M S.M. ... lib         submodule with edited files
    # These status lines are not a change:
    #   1 .M SC.. ... lib         submodule commit change, not staged
    #   # stash 1                 header that status.showStash adds
    return any(
        line[:1] in {"1", "2", "u", "?"}
        and not (line[:1] in {"1", "2"} and line[5:9] == "SC.." and line[2] == ".")
        for line in _git_run(worktree, *args).stdout.split("\n")
    )


def status_counts(worktree: Path, *, timeout: float | None = None) -> StatusCounts:
    """Count the staged, modified, and untracked (non-ignored) files in ``worktree``.

    A file both staged and modified again counts in both; a conflict counts as
    modified. Status takes no optional locks.
    """
    args = [
        "--no-optional-locks",
        "status",
        "--porcelain=v2",
        "--untracked-files=normal",
    ]
    output = _git_run(worktree, *args, timeout=timeout).stdout
    staged = modified = untracked = 0
    # Each entry ends at \n; a path with a newline is quoted.
    for line in output.split("\n"):
        kind = line[:1]
        if kind in {"1", "2"}:
            staged += line[2:3] != "."
            modified += line[3:4] != "."
        elif kind == "u":
            modified += 1
        elif kind == "?":
            untracked += 1
    return StatusCounts(staged, modified, untracked)


def remote_branch_refs(main: Path) -> list[tuple[str, str]]:
    """Return the remote and branch of every remote-tracking branch, ``HEAD`` aside."""
    remote_names = remotes(main)
    if not remote_names:
        return []
    fmt = "--format=%(refname:lstrip=2)"
    refs = _git_run(main, "for-each-ref", fmt, "refs/remotes/").stdout.splitlines()
    # Match longest remote prefix first so slash-prefixed remotes like `corp` and
    # `corp/mirror` never double-match or emit bogus `mirror/HEAD` entries.
    longest_prefixes = [
        (remote, f"{remote}/") for remote in sorted(remote_names, key=len, reverse=True)
    ]
    branches_by_remote: dict[str, list[str]] = {remote: [] for remote in remote_names}
    for ref in refs:
        for remote, prefix in longest_prefixes:
            if ref.startswith(prefix):
                branch = ref.removeprefix(prefix)
                if branch != "HEAD":
                    branches_by_remote[remote].append(branch)
                break
    return [
        (remote, branch)
        for remote in remote_names
        for branch in branches_by_remote[remote]
    ]


def upstream(main: Path, branch: str) -> str | None:
    """Return the full name of the ref ``branch`` tracks, if any.

    feat tracking origin/feat  -> refs/remotes/origin/feat
    """
    ref = f"{branch}@{{upstream}}"
    result = _git_run(main, "rev-parse", "--symbolic-full-name", ref, check=False)
    return result.stdout.strip() or None


def remote_branches(main: Path, branch: str) -> list[str]:
    """Return ``<remote>/<branch>`` for every remote that has ``branch``."""
    remote_names = remotes(main)
    if not remote_names:
        return []
    refs = [f"refs/remotes/{remote}/{branch}" for remote in remote_names]
    output = _git_run(main, "for-each-ref", "--format=%(refname)", "--", *refs).stdout
    present = set(output.splitlines())
    return [
        f"{remote}/{branch}"
        for remote, ref in zip(remote_names, refs, strict=True)
        if ref in present
    ]


def tracked(checkout: Path, paths: Sequence[str]) -> set[str]:
    """Return which of ``paths`` (relative to ``checkout``) are tracked there."""
    if not paths:
        return set()
    output = _git_run(checkout, "ls-files", "-z").stdout
    return set(paths).intersection(output.split("\0"))


def config_key_value_pairs(cwd: Path, pattern: str) -> dict[str, str]:
    """Return the git config entries whose keys match the regexp ``pattern``."""
    result = _git_run(cwd, "config", "--get-regexp", pattern, check=False)
    if result.returncode not in {0, 1}:
        raise GitError(proc.failure("git config", result))
    return _pairs(result.stdout)


def branch_config_key(branch: str, name: str) -> str:
    """Return the git config key for ``name`` on ``branch``.

    branch u/dana/login, name git-wt-task  -> branch.u/dana/login.git-wt-task
    """
    return f"branch.{branch}.{name}"


def config_get_local(cwd: Path, key: str) -> str | None:
    """Return ``key`` from the repository's own git config, or ``None`` when unset."""
    result = _git_run(cwd, "config", "--local", "--get", key, check=False)
    if result.returncode == 1:
        return None
    if result.returncode != 0:
        raise GitError(proc.failure(f"git config --local --get {key}", result))
    return result.stdout.strip()


def config_set(cwd: Path, key: str, value: str) -> None:
    """Set ``key`` to ``value`` in the repository's own git config."""
    _git_run(cwd, "config", key, value)


def worktree_list(main: Path) -> list[GitWorktreeEntry]:
    """Parse ``git worktree list --porcelain``; the main worktree is listed first."""
    output = _git_run(main, "worktree", "list", "--porcelain").stdout
    entries: list[GitWorktreeEntry] = []
    for block in output.strip().split("\n\n"):
        fields = _pairs(block)
        path = fields.get("worktree")
        if path is None:
            continue
        branch = fields.get("branch", "").removeprefix("refs/heads/") or None
        head = fields.get("HEAD")
        entries.append(
            GitWorktreeEntry(Path(path), branch, head, locked="locked" in fields),
        )
    return entries


def worktree_add_existing(main: Path, path: Path, branch: str) -> None:
    """Check out the existing local ``branch`` into a new worktree at ``path``."""
    _git_run(main, "worktree", "add", str(path), branch)


def worktree_add_tracking(main: Path, path: Path, branch: str, remote_ref: str) -> None:
    """Create ``branch`` tracking ``remote_ref`` and check it out at ``path``."""
    _git_run(main, "worktree", "add", "--track", "-b", branch, str(path), remote_ref)


def worktree_add_new(main: Path, path: Path, branch: str, base: str) -> None:
    """Create ``branch`` from ``base``, without an upstream, and check it out."""
    _git_run(main, "worktree", "add", "--no-track", "-b", branch, str(path), base)


def worktree_add_detached(main: Path, path: Path) -> None:
    """Register a worktree at ``path`` on main/'s HEAD, detached and with no files.

    Its index is unborn, so the first checkout there writes every file.
    """
    _git_run(main, "worktree", "add", "--no-checkout", "--detach", str(path))


def submodule_paths(worktree: Path) -> dict[str, str]:
    """Return the name and path of each submodule ``.gitmodules`` in ``worktree`` lists.

    Empty when ``worktree`` has no ``.gitmodules``. Entries whose path is empty,
    absolute, or climbs out with ``..``, or whose name is empty, contains
    backslashes or control characters, or has ``.`` / ``..`` / empty segments,
    are left out:

        path = vendor/lib  -> {"lib": "vendor/lib"}
        path = ../lib      -> {}
    """
    if not (worktree / ".gitmodules").is_file():
        return {}
    pattern = r"^submodule\..+\.path$"
    args = ["config", "--file", ".gitmodules", "-z", "--get-regexp", pattern]
    result = _git_run(worktree, *args, check=False)
    # Accepts exit 1, which --get-regexp returns when no key matches.
    if result.returncode not in {0, 1}:
        raise GitError(proc.failure(f"git {' '.join(args)}", result))
    name_to_path: dict[str, str] = {}
    # With -z, each entry is "<key>\n<value>\0", e.g. "submodule.lib.path\nvendor/lib".
    for entry in result.stdout.split("\0"):
        key, _, path = entry.partition("\n")
        name = key.removeprefix("submodule.").removesuffix(".path")
        parts = PurePosixPath(path).parts
        if (
            key
            and path
            and not path.startswith("/")
            and ".." not in parts
            and _is_safe_submodule_name(name)
        ):
            name_to_path[name] = path
    return name_to_path


_ASCII_SPACE = 0x20
_ASCII_DEL = 0x7F


def _is_safe_submodule_name(name: str) -> bool:
    """Return whether ``name`` is safe to use under ``modules/`` and in git config."""
    if not name or "\\" in name:
        return False
    if any(ord(ch) < _ASCII_SPACE or ord(ch) == _ASCII_DEL for ch in name):
        return False
    return all(segment not in {"", ".", ".."} for segment in name.split("/"))


def submodule_commits(worktree: Path, paths: Iterable[str]) -> dict[str, str]:
    """Return the commit of each of ``paths`` that ``worktree`` has as a submodule."""
    paths = list(paths)
    return _submodule_entries(worktree, *paths) if paths else {}


def submodule_entry_paths(worktree: Path) -> list[str]:
    """Return the path of every submodule entry in the index of ``worktree``."""
    return list(_submodule_entries(worktree))


# Matches mode-160000 submodule entries in NUL-delimited `git ls-files --stage -z`
# output: "<mode> <object> <stage>\t<path>", e.g. "160000 1f3e… 0\tvendor/lib".
# Kept free of leading assertions so CPython's regex engine uses its literal
# prefix scan for "160000 "; record boundaries are checked via match.start().
_GITLINK_ENTRY_RE = re.compile(r"160000 ([^\0 ]+) \d+\t([^\0]+)")


def _submodule_entries(worktree: Path, *paths: str) -> dict[str, str]:
    """Return path -> commit for the submodule entries in the index of ``worktree``.

    With ``paths``, only the entries at those exact paths.

        vendor/lib is a submodule at 1f3e…, README.md a file  -> {"vendor/lib": "1f3e…"}
    """
    args = ["--literal-pathspecs", "ls-files", "--stage", "-z", "--", *paths]
    output = _git_run(worktree, *args).stdout
    return {
        match[2]: match[1]
        for match in _GITLINK_ENTRY_RE.finditer(output)
        if match.start() == 0 or output[match.start() - 1] == "\0"
    }


def restore_tracked(checkout: Path, path: str) -> None:
    """Write the files the index of ``checkout`` has at or under ``path`` back there."""
    pathspec = ["--literal-pathspecs"]
    # Checks first, because git checkout fails on a path the index has nothing under.
    if _git_run(checkout, *pathspec, "ls-files", "-z", "--", path).stdout:
        _git_run(checkout, *pathspec, "checkout", "--quiet", "--", path)


def submodule_modules_dir(worktree: Path) -> Path:
    """Return the folder where git keeps submodule repositories for ``worktree``.

    git keeps a submodule's repository under this folder even after its files
    are deleted, and checking the submodule out again reuses it.
    """
    return (
        worktree
        / _git_run(worktree, "rev-parse", "--git-path", "modules").stdout.strip()
    )


def submodule_repositories(git_dir: Path) -> dict[str, Path]:
    """Return each submodule repository git keeps in ``git_dir``, by name.

    ``git_dir`` is a worktree's git directory, and the repositories sit in its
    ``modules`` folder; a name with slashes, such as ``vendor/lib``, sits in nested
    folders. A submodule's own submodules sit in its repository's ``modules``
    folder:

        modules/vendor/lib            -> {"vendor/lib": <git_dir>/modules/vendor/lib}
        modules/lib/modules/inner     -> {"lib": ..., "lib/modules/inner": ...}
        no modules folder             -> {}
    """
    modules = git_dir / "modules"
    name_to_repository: dict[str, Path] = {}
    pending = [modules] if modules.is_dir() else []
    while pending:
        folder = pending.pop()
        if (folder / "HEAD").is_file() and (folder / "objects").is_dir():
            name_to_repository[folder.relative_to(modules).as_posix()] = folder
            nested = folder / "modules"
            if nested.is_dir() and not nested.is_symlink():
                pending.append(nested)
            continue
        pending += [
            child
            for child in folder.iterdir()
            if child.is_dir() and not child.is_symlink()
        ]
    return name_to_repository


def refs_hold_commits(repo: Path, commits: Iterable[str]) -> bool:
    """Return whether every one of ``commits`` is in the history of a ref in ``repo``.

    A ref is a branch, tag, or any other ref.

    Examples:
        main at C (A <- B <- C), [B]  -> True
        D fetched by its id, on no ref, [D]  -> False
        a commit ``repo`` lacks  -> False

    """
    args = ["rev-list", "-n1", *commits, "--not", "--all", "--"]
    result = _git_run(repo, *args, check=False)
    return result.returncode == 0 and not result.stdout.strip()


def submodule_clone(worktree: Path, name: str, path: str, source: Path) -> None:
    """Check out submodule ``name`` at ``path`` in ``worktree``, cloned from ``source``.

    git puts the clone where it keeps the submodule's repository for ``worktree``,
    with hardlinks to the objects of ``source``, which must have the commit that
    ``worktree`` pins the submodule to. The commit is checked out whatever the
    submodule's ``update`` setting says, and the shared git config is left as it
    is. ``path`` is treated literally so pathspec metacharacters never match
    other submodules.
    """
    # Clones from main/'s copy: a URL set with -c (or GIT_CONFIG_COUNT when the
    # submodule name contains '=') lasts for this one command, so the git config
    # all worktrees share keeps its own URL. git clones a submodule from a local
    # path only with protocol.file.allow=always, and --literal-pathspecs stops
    # glob/magic paths such as '*' from expanding to other submodules.
    base_args = [
        "--literal-pathspecs",
        "-c",
        "protocol.file.allow=always",
    ]
    update_args = [
        "submodule",
        "update",
        "--checkout",
        "--no-fetch",
        "--quiet",
        "--",
        path,
    ]
    if "=" not in name:
        _git_run(
            worktree,
            *base_args,
            "-c",
            f"submodule.{name}.url={source}",
            *update_args,
        )
        return
    # git -c splits on the first '=', so names containing '=' pass the URL via
    # GIT_CONFIG_COUNT / GIT_CONFIG_KEY_N / GIT_CONFIG_VALUE_N instead.
    env = dict(os.environ)
    raw_count = env.get("GIT_CONFIG_COUNT", "")
    count = int(raw_count) if raw_count.isdigit() else 0
    env["GIT_CONFIG_COUNT"] = str(count + 1)
    env[f"GIT_CONFIG_KEY_{count}"] = f"submodule.{name}.url"
    env[f"GIT_CONFIG_VALUE_{count}"] = str(source)
    argv = [git_path(), *base_args, *update_args]
    returncode = proc.stream(argv, cwd=worktree, env=env)
    if returncode != 0:
        msg = f"git submodule update failed (exit {returncode})"
        raise GitError(msg)


def copy_remote_refs(repo: Path, source: Path) -> None:
    """Make ``repo``'s ``origin`` remote-tracking refs those of ``source``.

    ``origin/HEAD`` is left out.
    """
    refspecs = [
        "+refs/remotes/origin/*:refs/remotes/origin/*",
        "^refs/remotes/origin/HEAD",
    ]
    _git_run(repo, "fetch", "--quiet", "--prune", "--no-tags", str(source), *refspecs)


def set_origin_head(repo: Path, ref: str | None) -> None:
    """Point ``origin/HEAD`` at ``ref``, or delete it when ``ref`` is ``None``."""
    if ref is None:
        _git_run(repo, "update-ref", "-d", "--no-deref", "refs/remotes/origin/HEAD")
    else:
        _git_run(repo, "symbolic-ref", "refs/remotes/origin/HEAD", ref)


NO_SUCH_REMOTE_EXIT = 2


def origin_url(repo: Path) -> str | None:
    """Return the URL of ``origin``, or ``None`` when ``repo`` has no ``origin``."""
    result = _git_run(repo, "remote", "get-url", "origin", check=False)
    if result.returncode == 0:
        return result.stdout.strip() or None
    if result.returncode == NO_SUCH_REMOTE_EXIT or "origin" not in remotes(repo):
        return None
    raise GitError(proc.failure("git remote get-url origin", result))


def reset_hard(worktree: Path) -> None:
    """Reset the index and tracked files in ``worktree`` to ``HEAD``.

    Submodule recursion is disabled so submodules stay untouched.
    """
    _git_run(worktree, "-c", "submodule.recurse=false", "reset", "--hard", "--quiet")


def stash_create(worktree: Path) -> str | None:
    """Snapshot tracked edits in ``worktree`` without updating ``refs/stash``.

    Passes fallback author/committer identity so ``user.useConfigOnly=true`` or
    unset git identity never blocks snapshotting. Returns the dangling stash
    commit SHA, or ``None`` when there are no tracked changes. Raises
    ``GitError`` when ``git stash create`` fails (such as an unmerged index).
    """
    result = _git_run(
        worktree,
        "-c",
        "submodule.recurse=false",
        "-c",
        "user.name=git-wt",
        "-c",
        "user.email=git-wt@localhost",
        "stash",
        "create",
    )
    return result.stdout.strip() or None


def stash_apply(worktree: Path, commit: str) -> None:
    """Restore tracked index and working-tree edits from ``commit``."""
    _git_run(
        worktree,
        "-c",
        "submodule.recurse=false",
        "stash",
        "apply",
        "--quiet",
        "--index",
        commit,
    )


def set_origin_url(repo: Path, url: str) -> None:
    """Point ``origin`` at ``url``."""
    _git_run(repo, "remote", "set-url", "origin", url)


def switch_to(checkout: Path, commit: str, branch: str) -> None:
    """Check out ``commit`` in ``checkout`` on ``branch``.

    ``branch`` is created or reset there, with no upstream. Local changes to
    tracked files are discarded.
    """
    args = ["--no-track", "--force-create", branch, commit]
    _git_run(checkout, "switch", "--quiet", "--discard-changes", *args)


def worktree_remove(main: Path, path: Path, *, locked: bool = False) -> None:
    """Remove the worktree at ``path``, whatever local changes or submodules it has.

    ``locked`` also removes a locked one. Callers check first that nothing would
    be lost.
    """
    flags = ["--force", "--force"] if locked else ["--force"]
    _git_run(main, "worktree", "remove", *flags, str(path))


def branch_delete(main: Path, *branches: str) -> None:
    """Delete the local ``branches`` regardless of their merge state."""
    _git_run(main, "branch", "-D", *branches)
