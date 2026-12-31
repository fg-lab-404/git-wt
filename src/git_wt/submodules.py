# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Check out a worktree's submodules from main/'s copies, and guard their work."""

import shutil
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from git_wt import console
from git_wt.errors import GitError, GitWtError
from git_wt.external_clis import git
from git_wt.log import logger
from git_wt.project import (
    MAIN_DIR,
    WORKTREES_DIR,
    Project,
    canonical_root,
    read_admin_gitdir,
    read_gitdir_pointer,
    worktree_admin_entries,
)

# Keeps commits fetched by their id from garbage collection: each gets a ref here.
FETCHED_REFS = "refs/git-wt/fetched/"
FETCHED_REF_GLOBS = (f"{FETCHED_REFS}*",)


@dataclass(frozen=True)
class _PinnedSubmodule:
    """One submodule entry pinned to a commit in a worktree's index."""

    name: str
    path: str
    commit: str


def checked_out(checkout: Path) -> dict[str, str]:
    """Return the name and path of each submodule checked out in ``checkout``.

    Paths are relative to ``checkout``. A submodule counts when its folder has a
    checkout and the index of ``checkout`` has a submodule entry at that path.
    """
    name_to_checked_out_path = {
        name: path
        for name, path in git.submodule_paths(checkout).items()
        if _is_checked_out(checkout, path)
    }
    path_to_commit = git.submodule_commits(checkout, name_to_checked_out_path.values())
    return {
        name: path
        for name, path in name_to_checked_out_path.items()
        if path in path_to_commit
    }


def checked_out_paths(checkout: Path) -> list[str]:
    """Return the path of each submodule entry in the index that is checked out.

    Reads only the index and the working tree, so it still works when
    ``.gitmodules`` cannot be parsed.
    """
    return [
        path
        for path in git.submodule_entry_paths(checkout)
        if _is_checked_out(checkout, path)
    ]


def check_out_from_main(project: Project, worktree: Path, branch: str | None) -> None:
    """Check out each submodule of ``worktree`` from main/'s copy of it.

    The clone shares the objects of main/'s copy and gets that copy's origin and
    remote-tracking refs. For each submodule, with ``branch`` "feat":

        checked out in main/                 -> cloned at the commit ``worktree``
                                                pins it to, on a new branch feat
        the same, ``branch`` None            -> the same, detached
        not checked out in main/             -> stays empty
        main/'s copy has no remote "origin"  -> stays empty
        already checked out in ``worktree``  -> left as it is
        git still has its repository         -> stays empty
    """
    submodule_name_to_path = git.submodule_paths(worktree)
    path_to_commit = git.submodule_commits(worktree, submodule_name_to_path.values())
    missing = [
        sub
        for sub in _pinned(submodule_name_to_path, path_to_commit)
        if not _is_checked_out(worktree, sub.path)
    ]
    if missing:
        _clone_missing(worktree, branch, missing, _submodule_paths_in_main(project))


def sync(
    project: Project,
    worktree: Path,
    branch: str,
    paths_checked_out_before: Collection[str],
    *,
    force: bool,
) -> None:
    """Update the submodules in ``worktree`` to the commits its HEAD now pins.

    Call it after the branch gets new commits, such as when ``git-wt pull`` updates
    it. HEAD pins each submodule to one commit. ``paths_checked_out_before`` holds
    the paths of the submodules that were checked out before the branch changed.

    Examples, with ``branch`` "feat":
        checked out, pinned to a new commit -> moved to that commit, on feat
        checked out, pinned to its commit   -> unchanged
        checked out before, no longer pinned -> its folder is deleted
        pinned, not checked out             -> cloned from main/'s copy, as
                                               ``check_out_from_main`` does

    A commit the submodule lacks is fetched through main/'s copy of it. A
    submodule whose commit can't be fetched stays as it is, with a warning.
    ``force`` also resets a submodule that is already at its commit, discarding
    changes to its tracked files.
    """
    submodule_name_to_path = git.submodule_paths(worktree)
    path_to_commit = git.submodule_commits(
        worktree,
        {*paths_checked_out_before, *submodule_name_to_path.values()},
    )
    for path in paths_checked_out_before:
        if path not in path_to_commit and _is_checked_out(worktree, path):
            _drop(worktree, path)
    checked_out_submodules: list[_PinnedSubmodule] = []
    missing_submodules: list[_PinnedSubmodule] = []
    for sub in _pinned(submodule_name_to_path, path_to_commit):
        if _is_checked_out(worktree, sub.path):
            checked_out_submodules.append(sub)
        else:
            missing_submodules.append(sub)
    name_to_path_in_main = (
        _submodule_paths_in_main(project)
        if checked_out_submodules or missing_submodules
        else {}
    )
    for sub in checked_out_submodules:
        source = name_to_path_in_main.get(sub.name)
        try:
            moved = _move(worktree / sub.path, sub.commit, branch, source, force=force)
        except GitError as exc:
            console.warn(f"left submodule {sub.path} as it was: {exc}")
            continue
        if moved:
            where = _commit_on_branch(sub.commit, branch)
            console.ok(f"Moved submodule {sub.path} to {where}")
    if missing_submodules:
        _clone_missing(
            worktree,
            branch,
            missing_submodules,
            name_to_path_in_main,
            keep_going=True,
        )


def _drop(worktree: Path, path: str) -> None:
    """Delete the checkout at ``path`` of a submodule ``worktree`` no longer has.

    Files ``worktree`` tracks there now are written back. A ``path`` that is a
    symlink or leads out of ``worktree`` is left alone.
    """
    target = worktree / path
    if target.is_symlink() or not target.resolve().is_relative_to(worktree.resolve()):
        console.warn(f"left {path} alone: it is a symlink or leads out of the worktree")
        return
    shutil.rmtree(target)
    git.restore_tracked(worktree, path)
    console.note(f"removed submodule {path}, which the worktree no longer has")


def _pinned(
    submodule_name_to_path: Mapping[str, str],
    path_to_commit: Mapping[str, str],
) -> list[_PinnedSubmodule]:
    """Return each submodule pinned to a commit in the index.

    {"lib": "vendor/lib"}, {"vendor/lib": "1f3e…"}
        -> [_PinnedSubmodule("lib", "vendor/lib", "1f3e…")]
    {"lib": "vendor/lib"}, {}
        -> []
    """
    return [
        _PinnedSubmodule(name, path, path_to_commit[path])
        for name, path in submodule_name_to_path.items()
        if path in path_to_commit
    ]


def _clone_missing(
    worktree: Path,
    branch: str | None,
    missing: Sequence[_PinnedSubmodule],
    name_to_path_in_main: Mapping[str, Path],
    *,
    keep_going: bool = False,
) -> None:
    """Clone each submodule in ``missing`` from main/'s copy into ``worktree``.

    A commit main/'s copy can't fetch raises ``GitError``; with ``keep_going``,
    that submodule stays empty, with a warning.
    """
    modules_dir: Path | None = None
    for sub in missing:
        source = name_to_path_in_main.get(sub.name)
        if source is None:
            console.note(
                f"left submodule {sub.path} empty: main/ has not checked it out",
            )
            continue
        source_origin_url = git.origin_url(source)
        if source_origin_url is None:
            console.note(
                f"left submodule {sub.path} empty: "
                "main/'s copy has no remote named origin",
            )
            continue
        if modules_dir is None:
            modules_dir = git.submodule_modules_dir(worktree)
        repo_path = modules_dir / sub.name
        if (
            repo_path.resolve().is_relative_to(modules_dir.resolve())
            and repo_path.is_dir()
        ):
            console.note(
                f"left submodule {sub.path} empty: git still has its repository from "
                f"an earlier checkout; run: git submodule update -- {sub.path}",
            )
            continue
        try:
            _fetch_missing(source, sub.commit)
        except GitError as exc:
            if not keep_going:
                raise
            console.warn(f"left submodule {sub.path} empty: {exc}")
            continue
        if not _clone(source, source_origin_url, worktree, sub):
            console.note(f"left submodule {sub.path} empty: git did not check it out")
            continue
        if branch is not None:
            git.switch_to(worktree / sub.path, sub.commit, branch)
        where = _commit_on_branch(sub.commit, branch)
        console.ok(f"Checked out submodule {sub.path} at {where}")


def _clone(
    source: Path,
    source_origin_url: str,
    worktree: Path,
    sub: _PinnedSubmodule,
) -> bool:
    """Clone ``source`` for ``sub`` into ``worktree`` at ``sub.commit``.

    ``source`` must have ``sub.commit``. The clone takes ``source_origin_url`` and
    the remote-tracking refs of ``source``, and none of its branches. Return
    whether git checked the submodule out.
    """
    logger.info("cloning submodule %s at %s from %s", sub.path, sub.commit, source)
    git.submodule_clone(worktree, sub.name, sub.path, source)
    if not _is_checked_out(worktree, sub.path):
        return False
    clone = worktree / sub.path
    # Gives the clone the same origin as main/'s copy: git cloned main/'s copy as
    # origin, so origin's URL is a local path and its remote-tracking refs are
    # main/'s copy's branches. Copies main/'s copy's own origin URL and refs
    # instead, and deletes the local branches the clone made.
    git.copy_remote_refs(clone, source)
    git.set_origin_head(clone, git.origin_head(source))
    git.set_origin_url(clone, source_origin_url)
    branches = list(git.branch_tips(clone))
    if branches:
        git.branch_delete(clone, *branches)
    return True


def _move(
    clone: Path,
    commit: str,
    branch: str,
    source: Path | None,
    *,
    force: bool,
) -> bool:
    """Check out ``commit`` on ``branch`` in ``clone``; return whether HEAD moved.

    When the clone lacks ``commit``, it comes through ``source`` (main/'s copy), or
    from the clone's own origin when ``source`` is None. A clone already at
    ``commit`` on ``branch`` is left alone unless ``force``.
    """
    head_commit, head_branch = git.head(clone)
    if head_commit == commit and head_branch == branch and not force:
        return False
    if head_commit != commit and not _has_commit(clone, commit):
        # Gets the commit into main/'s copy first, from its origin if needed, then
        # copies it into the clone from there. Without a copy in main/, the clone
        # fetches it from its own origin.
        _fetch_missing(source or clone, commit)
        if source is not None:
            git.fetch_commit_from(clone, source, commit)
    git.switch_to(clone, commit, branch)
    return head_commit != commit


def _fetch_missing(repo: Path, commit: str) -> None:
    """Fetch ``commit`` from the origin of ``repo`` unless a ref in ``repo`` holds it.

    When no branch of origin has it, it is fetched by its id into
    ``refs/git-wt/fetched/<commit>``, which keeps it reachable and safe from
    garbage collection.
    """
    if _has_anchored_commit(repo, commit):
        return
    logger.info("fetching %s into %s", commit, repo)
    git.fetch(repo)
    if not _has_anchored_commit(repo, commit):
        git.fetch(repo, f"{commit}:{FETCHED_REFS}{commit}")


def validate_submodules_with_unpushed_commits(
    project: Project,
    worktree: Path,
    submodule_name_to_path: Mapping[str, str] | None = None,
    *,
    deleting_worktree: bool = False,
    fix_hint: str,
) -> None:
    """Raise if a submodule of ``worktree`` holds commits that would be lost.

    A commit is lost when no remote has it and main/'s copy of the submodule does
    not hold it on any branch, tag, or other ref either. Commits are lost in two cases:
    1. Pull: ``git-wt pull`` moves the checked-out submodules to other commits.
    2. Remove: the whole worktree is deleted (``deleting_worktree``).

    ``submodule_name_to_path`` maps submodule name -> path for the submodules
    checked out in ``worktree``; when ``None``, it is discovered from ``worktree``
    when present on disk. With ``deleting_worktree``, these are checked too:
    - submodules whose files are gone, but whose repository git still keeps
    - submodules inside submodules
    - a repository at a submodule's path that ``.gitmodules`` does not list

    Examples (``api`` has a commit that is not pushed):
        main/'s ``api`` holds it on no ref -> GitWtError, message ends with ``fix_hint``
        main/'s ``api`` holds it on a ref  -> no error
        ``api`` has nothing unpushed     -> no error
    """
    # Decides whether to scan every submodule repository, nested ones included,
    # for commits a deletion would lose: deleting the worktree removes them all,
    # while a pull only moves the checked-out ones and leaves every repository on
    # disk.
    scan_all_repositories_including_nested = deleting_worktree
    resolved_submodules, index_submodule_paths = _checked_out_for_validation(
        worktree,
        submodule_name_to_path,
        need_index_paths=scan_all_repositories_including_nested,
    )
    repositories_to_check = _repositories_to_validate(
        project,
        worktree,
        resolved_submodules,
        include_preserved=scan_all_repositories_including_nested,
    )

    name_to_path_in_main = (
        _submodule_paths_in_main(project) if repositories_to_check else {}
    )
    for name, repo, checkout in repositories_to_check:
        path_in_main = name_to_path_in_main.get(name)
        repo_is_git_dir = checkout is None
        if path_in_main is None:
            # Without a copy in main/, any unpushed commit in the repository
            # would be lost; commits fetched from origin under FETCHED_REFS count
            # as kept, while tags are skipped because main/ cannot vouch for
            # tags the clone inherited.
            if git.has_unpushed_work(
                repo,
                repo_is_git_dir=repo_is_git_dir,
                kept_ref_globs=FETCHED_REF_GLOBS,
            ):
                raise GitWtError(
                    _lost_commits_message(worktree, checkout or name, fix_hint),
                )
            continue
        # The commits that would be lost unless main/'s copy holds them on a ref.
        # Tags count here because main/'s copy vouches for tags the clone got from it.
        tips = git.unpushed_tips(
            repo,
            repo_is_git_dir=repo_is_git_dir,
            include_tags=True,
            kept_ref_globs=FETCHED_REF_GLOBS,
        )
        if tips and not git.refs_hold_commits(path_in_main, tips):
            raise GitWtError(
                _lost_commits_message(worktree, checkout or name, fix_hint),
            )
    if not (scan_all_repositories_including_nested and worktree.is_dir()):
        return
    # Finds repositories added with `git add <dir>`: submodule entries
    # .gitmodules does not list. Their history lives only in <dir>/.git, which
    # deleting the worktree removes and main/ has no copy of, so any unpushed
    # commit there is lost.
    checked_out_path_set = set(resolved_submodules.values())
    entry_paths = (
        git.submodule_entry_paths(worktree)
        if index_submodule_paths is None
        else index_submodule_paths
    )
    for path in entry_paths:
        is_embedded_repository = (
            path not in checked_out_path_set and (worktree / path / ".git").is_dir()
        )
        if is_embedded_repository and git.has_unpushed_work(worktree / path):
            raise GitWtError(_lost_commits_message(worktree, path, fix_hint))


def _repositories_to_validate(
    project: Project,
    worktree: Path,
    resolved_submodules: Mapping[str, str],
    *,
    include_preserved: bool,
) -> list[tuple[str, Path, str | None]]:
    """Return ``(name, repo, checkout_path)`` entries to check for unpushed commits.

    Deduplicates preserved repositories under ``.git/worktrees/<id>/modules/``
    by resolved gitdir, so a standalone replacement clone at the checkout path
    never masks a preserved ``modules/`` repository.
    """
    repositories: list[tuple[str, Path, str | None]] = []
    checked_git_dirs: set[Path] = set()
    for name, path in resolved_submodules.items():
        checkout_dir = worktree / path
        repositories.append((name, checkout_dir, path))
        gitdir_target = read_gitdir_pointer(checkout_dir / ".git")
        if gitdir_target is not None:
            checked_git_dirs.add(canonical_root(gitdir_target))
    git_dir = _worktree_git_dir(project, worktree) if include_preserved else None
    if git_dir is not None:
        repositories.extend(
            (name, repo, None)
            for name, repo in git.submodule_repositories(git_dir).items()
            if canonical_root(repo) not in checked_git_dirs
        )
    return repositories


def _checked_out_for_validation(
    worktree: Path,
    submodule_name_to_path: Mapping[str, str] | None,
    *,
    need_index_paths: bool,
) -> tuple[Mapping[str, str], list[str] | None]:
    """Return ``(checked_out_map, index_submodule_paths)`` for validation.

    When ``submodule_name_to_path`` is ``None`` and ``need_index_paths`` is true,
    one ``git ls-files --stage`` pass feeds both the checked-out map and the
    embedded-repository scan.
    """
    if submodule_name_to_path is not None:
        return submodule_name_to_path, None
    if not worktree.is_dir():
        empty: dict[str, str] = {}
        return empty, None
    if not need_index_paths:
        return checked_out(worktree), None
    name_to_path = git.submodule_paths(worktree)
    index_paths = git.submodule_entry_paths(worktree)
    index_path_set = set(index_paths)
    resolved = {
        name: path
        for name, path in name_to_path.items()
        if path in index_path_set and _is_checked_out(worktree, path)
    }
    return resolved, index_paths


def _worktree_git_dir(project: Project, worktree: Path) -> Path | None:
    """Return the admin dir under ``main/.git/worktrees/`` for ``worktree``, if any.

    Reads ``<worktree>/.git`` directly when ``worktree`` exists on disk, and falls
    back to scanning ``main/.git/worktrees/`` when it was deleted by hand.
    """
    target = canonical_root(worktree)
    admin_root = canonical_root(project.root) / MAIN_DIR / ".git" / WORKTREES_DIR
    candidate = read_gitdir_pointer(worktree / ".git")
    if candidate is not None and canonical_root(candidate.parent) == admin_root:
        recorded = read_admin_gitdir(candidate)
        if recorded is not None and canonical_root(recorded.parent) == target:
            return candidate
    return next(
        (
            entry.path
            for entry in worktree_admin_entries(project).values()
            if canonical_root(entry.resolved_gitdir().parent) == target
        ),
        None,
    )


def _lost_commits_message(worktree: Path, submodule: str, fix_hint: str) -> str:
    """Return the error for commits only ``submodule`` of ``worktree`` holds.

    vendor/lib, "push them"  -> "submodule vendor/lib in <worktree> has commits
                                 that are on no remote; push them"
    """
    return (
        f"submodule {submodule} in {worktree} has commits that are on no remote; "
        f"{fix_hint}"
    )


def _submodule_paths_in_main(project: Project) -> dict[str, Path]:
    """Return the path of each submodule main/ has checked out, by name.

    lib checked out at main/vendor/lib  -> {"lib": <project>/main/vendor/lib}
    """
    return {
        name: project.main / path for name, path in checked_out(project.main).items()
    }


def _commit_on_branch(commit: str, branch: str | None) -> str:
    """Return where a submodule sits, for messages.

    1f3e9a2c…, "feat"  -> "1f3e9a2 on feat"
    1f3e9a2c…, None    -> "1f3e9a2"
    """
    short = console.short_sha(commit)
    return short if branch is None else f"{short} on {branch}"


def _is_checked_out(checkout: Path, path: str) -> bool:
    """Return whether the submodule at ``path`` in ``checkout`` is checked out."""
    return (checkout / path / ".git").exists()


def _has_commit(repo: Path, commit: str) -> bool:
    """Return whether ``repo`` has the commit ``commit``."""
    return git.ref_exists(repo, f"{commit}^{{commit}}")


def _has_anchored_commit(repo: Path, commit: str) -> bool:
    """Return whether ``repo`` has ``commit`` reachable from some ref."""
    return _has_commit(repo, commit) and git.refs_hold_commits(repo, [commit])
