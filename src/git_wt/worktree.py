# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Create, remove, and look up worktrees. Commands and code-agent hooks share this."""

import functools
import os
import shlex
import shutil
import signal
import time
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Self

from git_wt import (
    change_requests,
    console,
    hooks,
    manifest,
    naming,
    proc,
    providers,
    submodules,
    task,
)
from git_wt.change_requests import (
    GITHUB_TERMS,
    ChangeRequestCheckout,
    ChangeRequestHead,
    ChangeRequestNumber,
    ChangeRequestRef,
    ChangeRequestUrl,
    ProviderTerms,
)
from git_wt.config import DEFAULT_PROVIDER, ProjectConfig
from git_wt.errors import GitError, GitWtError
from git_wt.external_clis import git
from git_wt.external_clis.git import GitWorktreeEntry
from git_wt.hooks import HookContext
from git_wt.log import logger
from git_wt.naming import UserIdentity
from git_wt.project import Project, comparable_path
from git_wt.providers import (
    ChangeRequestCommits,
    ChangeRequestView,
    RepoProvider,
)
from git_wt.task import Task

NO_WORKTREES = "No worktrees. Create one with: git-wt add <name>"
MERGED_PR_TIMEOUT = 10.0
USER_KEYS_REGEXP = r"^user\.(name|email)$"
STATUS_WORKERS = 8


@dataclass(frozen=True)
class Worktree:
    """A worktree of the project. Two worktrees are equal when path and branch are.

    Attributes:
        path: The worktree's folder.
        branch: The branch checked out there; ``None`` when HEAD is detached.
        head: The commit HEAD points at.
        locked: Whether ``git worktree lock`` locked it.

    """

    path: Path
    branch: str | None
    head: str | None = field(default=None, compare=False)
    locked: bool = field(default=False, compare=False)

    @classmethod
    def from_git_entry(cls, entry: GitWorktreeEntry) -> Self:
        """Return the worktree that one entry of ``git worktree list`` describes."""
        return cls(entry.path, entry.branch, entry.head, locked=entry.locked)

    @property
    def label(self) -> str:
        """Return the branch name, or ``(detached)`` for a detached worktree."""
        return self.branch or "(detached)"

    def code_changes(self, *, deadline: float | None = None) -> str:
        """Describe the local changes in this worktree, as ``StatusCounts`` prints them.

        - changes in the worktree -> ``+2 ~3 ?1``
        - no changes -> ``clean``
        - directory gone -> ``missing``
        - git fails, or ``deadline`` (a ``time.monotonic`` value) passes -> ``""``
        """
        try:
            if not self.path.is_dir():
                return "missing"
            timeout = None if deadline is None else deadline - time.monotonic()
            if timeout is not None and timeout <= 0:
                return ""
            return str(git.status_counts(self.path, timeout=timeout))
        except (GitWtError, OSError) as exc:
            logger.info("no status for %s: %s", self.path, exc)
            return ""


def code_change_rows(
    worktrees: Sequence[Worktree],
    *,
    budget: float | None = None,
) -> list[tuple[str, str]]:
    """Return each worktree's branch and local changes, as list and TAB show them.

    The worktrees are read in parallel, and all within ``budget`` seconds when given:
    git is stopped at the deadline, and a worktree it doesn't finish gets ``""``.
    """
    deadline = None if budget is None else time.monotonic() + budget
    describe = functools.partial(Worktree.code_changes, deadline=deadline)
    with ThreadPoolExecutor(max_workers=STATUS_WORKERS) as pool:
        found = pool.map(describe, worktrees)
        return [(wt.label, text) for wt, text in zip(worktrees, found, strict=True)]


def list_worktrees(project: Project, *, include_main: bool = False) -> list[Worktree]:
    """Return the worktrees git lists for ``project``.

    For example:
        include_main=False  -> [worktrees/a, worktrees/b, tasks/x/repo]
        include_main=True   -> [main/, worktrees/a, worktrees/b, tasks/x/repo]
    """
    listed = [Worktree.from_git_entry(e) for e in git.worktree_list(project.main)]
    return listed if include_main else listed[1:]


def worktree_at_path(
    project: Project,
    path: Path,
    worktrees: list[Worktree] | None = None,
) -> Worktree | None:
    """Return the worktree git lists at ``path``, or ``None``.

    worktrees/u/bob/fix-login  -> that worktree
    a symlink to it            -> that worktree   (paths are compared resolved)
    a plain folder             -> None
    """
    target = comparable_path(path)
    candidates = list_worktrees(project) if worktrees is None else worktrees
    return next((wt for wt in candidates if comparable_path(wt.path) == target), None)


def at_cwd(project: Project) -> Worktree | None:
    """Return the innermost worktree outside main/ that holds the working directory."""
    cwd = comparable_path(Path.cwd())
    paths = {comparable_path(wt.path): wt for wt in list_worktrees(project)}
    return next((paths[p] for p in (cwd, *cwd.parents) if p in paths), None)


def change_request_checkouts(project: Project) -> dict[str, ChangeRequestCheckout]:
    """Return the change request each branch holds, for branches that hold one."""
    config_pairs = git.config_key_value_pairs(
        project.main,
        change_requests.CR_KEYS_REGEXP,
    )
    return change_requests.checkouts(config_pairs)


def _describe_change_request_ref(
    project: Project,
    config: ProjectConfig,
    ref: ChangeRequestRef,
) -> str:
    """Return how error messages name ``ref`` without unnecessary provider detection."""
    if isinstance(ref, ChangeRequestNumber):
        return ref.describe(providers.provider_terms_for_project(project, config))
    return str(ref)


def _worktrees_holding_matching_change_requests(
    cr_by_branch: Mapping[str, ChangeRequestCheckout],
    worktrees: Iterable[Worktree],
    is_a_match: Callable[[ChangeRequestCheckout], bool],
) -> list[Worktree]:
    """Return the worktrees whose branch holds a change request ``is_a_match`` accepts.

    Worktree B has pull request 7 on pr/alice/pr-7-feature; worktree C has pull
    request 8, from the same-repo head branch fix-typo, on pr/bob/pr-8-fix-typo.
    By what ``is_a_match`` accepts:

        pull request 7                   -> [B]
        same-repo head branch fix-typo   -> [C]
        pull request 9                   -> []
    """
    matching_cr_branches = {
        branch for branch, checkout in cr_by_branch.items() if is_a_match(checkout)
    }
    return [wt for wt in worktrees if wt.branch in matching_cr_branches]


def _worktrees_by_branch_name(
    project: Project,
    worktrees: Iterable[Worktree],
) -> dict[str, Worktree]:
    """Return the worktree each branch name reaches.

    That is the worktree at ``worktrees/<branch>``, or else the task folder worktree
    that has the branch checked out.
    """
    found: dict[str, Worktree] = {}
    members: dict[str, Worktree] = {}
    for wt in worktrees:
        location = project.worktree_name(wt.path)
        if location is not None:
            found[location] = wt
        elif wt.branch is not None and task.worktree_task(project, wt.path) is not None:
            members[wt.branch] = wt
    return members | found


def resolve_branch(project: Project, config: ProjectConfig, name: str) -> str:
    """Turn user input into a branch name, noting on stderr when it was normalized."""
    branch = _resolve_branch_quiet(project, config, name)
    naming.note_normalized(name, naming.normalize(name))
    return branch


def _templated_branch(
    template: str,
    name: str,
    identity: UserIdentity,
) -> str | None:
    """Return ``template`` expanded for bare ``name``, or ``None`` if invalid as a ref.

    Template or identity errors (such as missing ``user.name``) still raise
    ``GitWtError``.
    """
    normalized = naming.sanitize_name(name)
    if not normalized:
        return None
    templated = naming.expand_template(template, normalized, identity)
    return templated if naming.is_valid_ref(templated) else None


def _resolve_branch_quiet(project: Project, config: ProjectConfig, name: str) -> str:
    """Turn user input into a branch name without emitting a normalization note."""
    identity = UserIdentity() if naming.has_slash(name) else _git_user_identity(project)
    return naming.resolve_branch(name, config.template, identity)


def _git_user_identity(project: Project) -> UserIdentity:
    """Return the user identity for naming templates from git's user settings."""
    return _user_identity(git.config_key_value_pairs(project.main, USER_KEYS_REGEXP))


def _user_identity(pairs: Mapping[str, str]) -> UserIdentity:
    """Return the user identity from git config ``pairs`` holding ``user.*``."""
    return naming.parse_user_identity(pairs.get("user.name"), pairs.get("user.email"))


def worktree_ids(
    project: Project,
    worktrees: Sequence[Worktree],
    template: str | None,
) -> dict[Worktree, tuple[str, ...]]:
    """Map each worktree to its worktree IDs.

    A worktree ID is a name ``git-wt switch``, ``remove`` and ``pull`` take to find
    a worktree.

    With the template ``u/{git_user_first_name}/{topic}`` and git user ``test``:

    u/test/feat            ->  feat, u/test/feat
    u/test/7               ->  u/test/7
    pr/alice/pr-7-feature  ->  pr-7, pr/alice/pr-7-feature
    develop                ->  develop   (no worktree is on u/test/develop)
    develop                ->  (left out, when a worktree is on u/test/develop)
    """
    config_pairs = git.config_key_value_pairs(
        project.main,
        f"{USER_KEYS_REGEXP}|{change_requests.CR_KEYS_REGEXP}",
    )
    identity = _user_identity(config_pairs)
    cr_by_branch = change_requests.checkouts(config_pairs)
    branch_to_worktree = _worktrees_by_branch_name(project, worktrees)
    ids: dict[Worktree, tuple[str, ...]] = {}
    for branch, wt in branch_to_worktree.items():
        # wt.branch is None when the worktree is detached.
        checkout = None if wt.branch is None else cr_by_branch.get(wt.branch)
        # pr-1 or mr-1
        candidates = [] if checkout is None else [checkout.worktree_id]
        # feat, u/test/feat
        candidates += naming.names_for_branch(branch, template, identity)
        # develop: a top-level branch also goes by its bare name
        if template is not None and _bare_branch_name_finds_worktree(
            branch,
            template,
            identity,
            branch_to_worktree,
        ):
            candidates.append(branch)
        # keep each worktree ID once, in priority order
        unique = dict.fromkeys(candidates)
        found = tuple(
            worktree_id
            for worktree_id in unique
            if _worktree_id_is_unambiguous(worktree_id, wt, cr_by_branch, worktrees)
        )
        if found:
            ids[wt] = found
    return ids


def _bare_branch_name_finds_worktree(
    branch: str,
    template: str,
    identity: UserIdentity,
    branch_to_worktree: Mapping[str, Worktree],
) -> bool:
    """Return whether ``worktree_by_id(branch)`` finds the worktree on ``branch``.

    Template ``u/{git_user_first_name}/{topic}``, git user ``test``;
    ``branch_to_worktree`` is as ``_worktrees_by_branch_name`` returns it:

        develop, no worktree on u/test/develop  -> True
        develop, a worktree on u/test/develop   -> False
        release/2.4                             -> False   (has a slash)
    """
    if naming.has_slash(branch):
        return False
    try:
        templated = _templated_branch(template, branch, identity)
    except GitWtError:
        return False
    return templated is None or templated not in branch_to_worktree


def _find_worktrees_for_change_request_ref(
    cr_by_branch: Mapping[str, ChangeRequestCheckout],
    worktrees: Sequence[Worktree],
    ref: ChangeRequestRef,
    worktree_id: str,
) -> list[Worktree]:
    """Return worktrees holding ``ref``, disambiguating dual-provider collisions."""
    holders = _worktrees_holding_matching_change_requests(
        cr_by_branch,
        worktrees,
        ref.matches,
    )
    # Single match, empty result, or non-numeric ref: no disambiguation needed.
    if len(holders) <= 1 or not isinstance(ref, ChangeRequestNumber):
        return holders
    # Exact branch name wins (e.g. `pr/alice/pr-7-feature` vs `mr/bob/mr-7-fix`).
    exact = [wt for wt in holders if wt.branch == worktree_id]
    if exact:
        return exact
    # Provider prefix (`pr-7`/`#7` vs `mr-7`/`!7`) narrows dual-provider collisions.
    hint = change_requests.infer_provider_from_number_ref(worktree_id)
    if hint is not None:
        narrowed = [
            wt
            for wt in holders
            if wt.branch is not None
            and (checkout := cr_by_branch.get(wt.branch)) is not None
            and checkout.provider == hint
        ]
        if narrowed:
            return narrowed
    return holders


def _worktree_id_is_unambiguous(
    worktree_id: str,
    wt: Worktree,
    cr_by_branch: Mapping[str, ChangeRequestCheckout],
    worktrees: Sequence[Worktree],
) -> bool:
    """Return whether ``git-wt switch <worktree_id>`` leads to ``wt`` and no other.

    If it does, ``worktree_id`` identifies ``wt`` without ambiguity. Worktree A is
    on u/bob/7; worktree B is on pr/alice/pr-7-feature, which holds pull request 7.
    As (worktree_id, wt):

        u/bob/7, A    -> True    (not a change request)
        pr-7, B       -> True    (B alone holds pull request 7)
        7, A          -> False   (7 is pull request 7, which B holds)
        7, A, no B    -> False   (no worktree holds pull request 7)
    """
    ref = change_requests.parse(worktree_id)
    if ref is None:
        # not a change request.
        return True
    holders = _find_worktrees_for_change_request_ref(
        cr_by_branch,
        worktrees,
        ref,
        worktree_id,
    )
    return holders == [wt]


def worktree_by_id(
    project: Project,
    config: ProjectConfig,
    worktree_id: str,
) -> Worktree:
    """Return the worktree ``git-wt switch <worktree_id>`` goes to.

    Template ``u/{git_user_first_name}/{topic}``, git user ``bob``; paths under
    ``worktrees/`` leave that part out. The rules go in this order:

        7                ->  pr/alice/pr-7-feature      (holds pull request 7)
        pr-7             ->  pr/alice/pr-7-feature      (holds pull request 7)
        fix-login        ->  u/bob/fix-login            (the template's branch)
        u/bob/fix-login  ->  u/bob/fix-login            (a slash: the branch as is)
        dark-mode        ->  ~/tasks/dark-mode/api      (task worktree on that branch)
        develop          ->  develop                    (no slash: the branch as is)
        fix-typo         ->  pr/bob/pr-8-fix-typo       (head branch of pull request 8)
        nothing          ->  error                      (no worktree on u/bob/nothing)
    """
    ref = change_requests.parse(worktree_id)
    if ref is not None:
        return _worktree_for_change_request_ref(project, config, ref, worktree_id)
    worktrees = list_worktrees(project)
    if naming.has_slash(worktree_id):
        branch: str | None = _resolve_branch_quiet(project, config, worktree_id)
    else:
        branch = _templated_branch(
            config.template,
            worktree_id,
            _git_user_identity(project),
        )
    if branch is not None:
        found = _worktree_on_local_branch(project, branch, worktrees)
        if found is not None:
            naming.note_normalized(worktree_id, naming.normalize(worktree_id))
            return found
    # Finds a worktree on a top-level branch such as `develop`, `_`, or `a._`,
    # which `add --remote` checks out under its own name when no remote has the
    # template's branch.
    if not naming.has_slash(worktree_id):
        found = _worktree_on_local_branch(project, worktree_id, worktrees)
        if found is not None:
            return found
    found = _worktree_for_change_request_head_branch(project, worktree_id, worktrees)
    if found is not None:
        return found
    if branch is None:
        branch = resolve_branch(project, config, worktree_id)
    naming.note_normalized(worktree_id, naming.normalize(worktree_id))
    raise _no_worktree_error(project, branch, worktrees)


def _worktree_for_change_request_ref(
    project: Project,
    config: ProjectConfig,
    ref: ChangeRequestRef,
    worktree_id: str,
) -> Worktree:
    """Return the one worktree whose branch holds the change request ``ref`` names.

    Worktree B is on pr/alice/pr-7-feature, which holds pull request 7. By the
    ``worktree_id`` that ``ref`` was parsed from:

        7, pr-7, alice:feature  -> B
        9                       -> error   (no worktree for pull request #9; ...)
        7, B's branch copied    -> error   (several worktrees hold pull request #7)
    """
    holders = _find_worktrees_for_change_request_ref(
        change_request_checkouts(project),
        list_worktrees(project),
        ref,
        worktree_id,
    )
    if len(holders) == 1:
        return holders[0]
    return _exactly_one_worktree(
        holders,
        worktree_id,
        _describe_change_request_ref(project, config, ref),
    )


def _worktree_on_local_branch(
    project: Project,
    branch: str,
    worktrees: list[Worktree],
) -> Worktree | None:
    """Return the worktree for ``branch``: under ``worktrees/``, else in a task folder.

    u/bob/fix-login  -> worktrees/u/bob/fix-login
    u/bob/dark-mode  -> ~/tasks/dark-mode/api   (a task worktree on that branch)
    u/bob/nothing    -> None
    """
    found = worktree_at_path(project, project.worktree_path(branch), worktrees)
    if found is not None:
        return found
    # A task worktree on the branch, outside worktrees/
    return _worktrees_by_branch_name(project, worktrees).get(branch)


def _worktree_for_change_request_head_branch(
    project: Project,
    head_branch: str,
    worktrees: list[Worktree],
) -> Worktree | None:
    """Return the worktree of a same-repo change request, by its head branch name.

    ``head_branch`` is the name copied from the pull/merge request page, such as
    fix-typo in ``main <- fix-typo``. A fork's branch, shown as owner:branch such
    as alice:feature, is handled by ``_worktree_for_change_request_ref``, not by
    this function.

    Worktree C is on pr/bob/pr-8-fix-typo, for pull request 8 (main <- fix-typo);
    worktree B is on pr/alice/pr-7-feature, for pull request 7
    (main <- alice:feature):

        fix-typo                     -> C
        feature                      -> None    (pull request 7 is from a fork)
        alice:feature                -> None    (fork: handled by ref lookup)
        fix-spelling                 -> None    (no pull request comes from it)
        fix-typo, C's branch copied  -> error   (several worktrees hold it)
    """
    holders = _worktrees_holding_matching_change_requests(
        change_request_checkouts(project),
        worktrees,
        lambda checkout: checkout.has_same_repo_head(head_branch),
    )
    if not holders:
        return None
    return _exactly_one_worktree(holders, head_branch, head_branch)


def _no_worktree_error(
    project: Project,
    branch: str,
    worktrees: list[Worktree],
) -> GitWtError:
    """Return the error for no worktree on ``branch``.

    u/bob/nothing  -> no worktree for branch 'u/bob/nothing' (expected at ...)
    u/bob/gone     -> the same, then how to fix the worktree git still lists
                      on u/bob/gone, whose folder was deleted or moved by hand
    """
    path = project.worktree_path(branch)
    msg = f"no worktree for branch {branch!r} (expected at {path})"
    lost = next(
        (wt for wt in worktrees if wt.branch == branch and not wt.path.exists()),
        None,
    )
    if lost is not None:
        msg = f"{msg}; {_missing_message(project, lost.path)}"
        if task.is_task_branch(project, branch):
            drop = f"git -C {console.shell_path(project.main)} branch -D {branch}"
            msg = f"{msg}; then delete the branch git-wt made for it: {drop}"
    return GitWtError(msg)


def _exactly_one_worktree(
    found: Sequence[Worktree],
    worktree_id: str,
    what: str,
) -> Worktree:
    """Return the one worktree in ``found``; none or several is an error.

    ``what`` names what ``worktree_id`` stands for in the error, as in
    ``no worktree for pull request #7; check it out with: git-wt add --remote 7``.
    """
    if len(found) == 1:
        return found[0]
    if not found:
        msg = (
            f"no worktree for {what}; check it out with: "
            f"git-wt add --remote {shlex.quote(worktree_id)}"
        )
        raise GitWtError(msg)
    paths = ", ".join(console.tilde_path(wt.path) for wt in found)
    msg = f"several worktrees hold {what}: {paths}"
    raise GitWtError(msg)


class BranchSourceType(Enum):
    """Where ``create`` may take the worktree's branch from.

    Template ``u/{git_user_first_name}/{topic}``, git user dana:

        login, LOCAL   -> u/dana/login, local or new; error if a remote has it
        login, REMOTE  -> u/dana/login if a remote has it, else login
        login, ANY     -> u/dana/login: local, tracking a remote's, or new
        7, LOCAL       -> error (pass --remote)
        7, REMOTE/ANY  -> the pull request's branch
    """

    LOCAL = auto()
    REMOTE = auto()
    ANY = auto()


@dataclass(frozen=True)
class CreatedWorktree:
    """Outcome of ``create``.

    Attributes:
        path: The new worktree's folder.
        branch: The branch checked out there.
        cr_number: The change request's number, for a pull/merge request checkout.
        cr_terms: Provider-native terms for reporting the change request.
        fork_owner: For a change request from a fork, the fork's owner or path,
            such as ``alice`` for ``alice:feature``; ``None`` otherwise.
        skipped_post_create_hooks: Whether the fork's post_create hooks were
            skipped, for the user to approve.

    """

    path: Path
    branch: str
    cr_number: int | None = None
    cr_terms: ProviderTerms = GITHUB_TERMS
    fork_owner: str | None = None
    skipped_post_create_hooks: bool = False

    @property
    def fork_name(self) -> str:
        """Return how messages name the fork: ``alice's fork``, or ``a fork``."""
        if self.fork_owner is not None and self.fork_owner:
            return f"{self.fork_owner}'s fork"
        return "a fork"

    def report_created(self) -> None:
        """Print the line that reports this new worktree.

        on u/dana/login           -> Created <path> on branch u/dana/login
        pull request 7, on pr/... -> Created <path> on branch pr/... (pull request #7)
        merge request 7, on mr/.. -> Created <path> on branch mr/... (merge request !7)
        """
        cr = (
            ""
            if self.cr_number is None
            else f" ({self.cr_terms.noun} {self.cr_terms.symbol}{self.cr_number})"
        )
        console.ok(
            f"Created {console.tilde_path(self.path)} on branch {self.branch}{cr}",
        )

    def note_skipped_hooks(self) -> None:
        """Note that this worktree's post_create hooks were skipped."""
        console.note(
            "skipped your post_create hooks, "
            f"which would run code from {self.fork_name}",
        )


@dataclass(frozen=True)
class _BranchToCheckOut:
    """The branch ``create`` adds a worktree for.

    Attributes:
        branch: The branch's name.
        cr_number: The change request's number, for a pull/merge request.
        cr_terms: Provider-native terms for this change request.
        provider: The provider that must check out ``source`` on the new branch.
        source: What the provider reports about the change request; set when the
            provider must check it out on the new branch.
        fork_owner: For a change request from a fork, the fork's owner or path;
            ``None`` otherwise.

    """

    branch: str
    cr_number: int | None = None
    cr_terms: ProviderTerms = GITHUB_TERMS
    provider: RepoProvider | None = None
    source: ChangeRequestView | None = None
    fork_owner: str | None = None

    @classmethod
    def from_change_request_checkout(cls, checkout: ChangeRequestCheckout) -> Self:
        """Return the existing branch that holds ``checkout``'s change request.

        pull request 7 from alice:feature, on pr/alice/pr-7-feature
            -> branch pr/alice/pr-7-feature, cr_number 7, fork_owner alice
        pull request 8 from fix-typo, on pr/bob/pr-8-fix-typo
            -> branch pr/bob/pr-8-fix-typo, cr_number 8, fork_owner None
        """
        owner = change_requests.fork_owner(checkout.head)
        return cls(
            checkout.branch,
            checkout.number,
            checkout.terms,
            fork_owner=owner,
        )


@dataclass(frozen=True)
class CreationOptions:
    """How ``create`` finds the branch and sets the new worktree up.

    Attributes:
        source_type: Where the branch may come from, as ``BranchSourceType`` tells.
        in_task: The task folder the worktree goes in; ``None`` puts it under
            ``worktrees/``.
        run_hooks: Whether to run the post_create hooks.

    """

    source_type: BranchSourceType
    in_task: Task | None = None
    run_hooks: bool = True


def create(
    project: Project,
    config: ProjectConfig,
    name: str,
    options: CreationOptions,
) -> CreatedWorktree:
    """Create the worktree for ``name``; either it fully succeeds or gets reverted.

    For example, in project api, with template ``u/{git_user_first_name}/{topic}``
    and git user dana:

        login                   -> branch u/dana/login, at worktrees/u/dana/login
        feat/login              -> branch feat/login, at worktrees/feat/login
        login, in_task=tasks/x  -> branch u/dana/login, at tasks/x/api
        login, REMOTE           -> branch u/dana/login, tracking origin/u/dana/login
        7 (or #7, pr-7, URL)    -> branch pr/bob/pr-7-fix-typo, for bob's pull
                                   request 7 from fix-typo; LOCAL refuses it
        9, from alice's fork    -> skipped_post_create_hooks=True when
                                   post_create hooks are set

    With ``in_task``, ``project`` is first listed in the task's config, and stays
    listed when the create fails; the caller holds the task lock.
    """
    in_task = options.in_task
    if in_task is not None:
        in_task.record_project(project)
    target = _branch_to_check_out(project, config, name, options.source_type)
    branch = target.branch
    path = (
        project.worktree_path(branch)
        if in_task is None
        else in_task.member_path(project)
    )
    # Folder deleted by hand, but git still lists it -> drop git's record of it
    # only after validating the branch source so a rejected create leaves git's
    # worktree registry untouched.
    stale = require_place_and_branch_free(
        project,
        path,
        branch,
        target.cr_number,
        target.cr_terms,
    )
    # Local branch `feat/login` already exists -> check it out; otherwise create it.
    branch_existed = git.branch_exists_local(project.main, branch)
    skip_post_create_hooks = (
        options.run_hooks and target.fork_owner is not None and bool(config.post_create)
    )
    plan = _drop_stale_after_branch_check(
        project.main,
        target,
        stale,
        branch_existed=branch_existed,
        source_type=options.source_type,
    )
    _make_empty_worktree_folder(project, path)
    try:
        if target.source is None or target.provider is None:
            # Check out the local branch, or a new one tracking the remote's
            # branch, or a new one from origin/HEAD, as source_type allows.
            if plan is None:
                plan = _plan_branch_add(
                    project.main,
                    branch,
                    branch_existed=branch_existed,
                    source_type=options.source_type,
                )
            _apply_branch_add_plan(project.main, path, branch, plan)
            # New task branch -> mark it, for remove to delete later.
            if in_task is not None and not branch_existed:
                task.mark_task_branch(project, branch)
        else:
            _checkout_and_record_change_request(
                project,
                path,
                branch,
                target.provider,
                target.source,
            )
        _set_up_from_main_and_run_hooks(
            project,
            config,
            path,
            branch,
            run_hooks=options.run_hooks and not skip_post_create_hooks,
        )
    # Hook fails or Ctrl-C mid-create -> remove the worktree and any new branch.
    except BaseException:
        mask = signal.pthread_sigmask(signal.SIG_BLOCK, proc.DEFERRED_SIGNALS)
        try:
            _rollback(project, path, branch, delete_branch=not branch_existed)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        raise
    logger.info("created worktree %s on branch %s", path, branch)
    return CreatedWorktree(
        path,
        branch,
        target.cr_number,
        target.cr_terms,
        target.fork_owner,
        skipped_post_create_hooks=skip_post_create_hooks,
    )


def _branch_to_check_out(
    project: Project,
    config: ProjectConfig,
    name: str,
    source_type: BranchSourceType,
) -> _BranchToCheckOut:
    """Return the branch ``create`` adds a worktree for, as ``source_type`` allows.

    Template ``u/{git_user_first_name}/{topic}``, git user dana:

        login, LOCAL or ANY  -> u/dana/login
        login, REMOTE        -> u/dana/login, or login   (as _remote_branch_name picks)
        7, REMOTE or ANY     -> the branch for change request 7
        7, LOCAL             -> error   (pass --remote)

    ``BranchSourceType.REMOTE`` fetches every remote first, for a name that is not a
    change request, and refuses a local branch that does not track the remote branch
    of its name.
    """
    branch = branch_without_network(project, config, name, source_type)
    if branch is not None:
        return _BranchToCheckOut(branch)
    ref = change_requests.parse(name)
    if ref is not None:
        if source_type is BranchSourceType.LOCAL:
            terms = (
                ref.terms
                if isinstance(ref, ChangeRequestUrl)
                else providers.provider_terms_for_project(project, config)
            )
            msg = f"{name!r} names a {terms.noun}; pass --remote to check it out"
            raise GitWtError(msg)
        return _resolve_change_request_target(project, config, ref, name)
    # Fetches every remote, so the checks below see each remote's latest branches.
    # Only REMOTE gets here, past branch_without_network and the change request check.
    logger.info("fetching every remote")
    if not git.fetch_all(project.main):
        console.warn("could not fetch every remote; going on with the rest")
    branch = _remote_branch_name(project, config, name)
    if git.branch_exists_local(project.main, branch):
        _require_tracking(project.main, branch)
    return _BranchToCheckOut(branch)


def branch_without_network(
    project: Project,
    config: ProjectConfig,
    name: str,
    source_type: BranchSourceType,
) -> str | None:
    """Return the branch ``create`` takes for ``name``, when known without the network.

    Template ``u/{git_user_first_name}/{topic}``, git user dana:

        login, LOCAL or ANY  -> u/dana/login
        login, REMOTE        -> None   (known once every remote is fetched)
        7                    -> None   (a change request: the provider names its branch)
    """
    if (
        source_type is BranchSourceType.REMOTE
        or change_requests.parse(name) is not None
    ):
        return None
    return resolve_branch(project, config, name)


def _remote_branch_name(project: Project, config: ProjectConfig, name: str) -> str:
    """Return the branch ``add --remote <name>`` checks out.

    Template ``u/{git_user_first_name}/{topic}``, git user dana:

        login, a remote has u/dana/login   -> u/dana/login
        login, no remote has u/dana/login  -> login
        feat/login                         -> feat/login   (has a slash)

    A template that can't name a branch raises, as for ``resolve_branch``.
    """
    if not naming.has_slash(name):
        templated = _templated_branch(
            config.template,
            name,
            _git_user_identity(project),
        )
        if templated is not None and git.remote_branches(project.main, templated):
            return templated
    naming.validate_ref(name)
    return name


def _resolve_change_request_target(
    project: Project,
    config: ProjectConfig,
    ref: ChangeRequestRef,
    name: str,
) -> _BranchToCheckOut:
    """Return the branch for the change request ``ref`` names.

    A branch that already holds it is reused with no provider call, except for a
    fork head label, which resolves to the newest change request from that branch.
    Otherwise the provider looks it up, and a new branch is named after its author,
    number, and head branch using the provider's prefix.
    """
    cr_by_branch = change_request_checkouts(project)
    # Reuse a locally recorded branch offline for numeric/URL refs; fork head
    # labels always query the provider for the newest request on that branch.
    if not isinstance(ref, ChangeRequestHead):
        stored = _find_stored_change_request_checkout(
            project,
            cr_by_branch,
            ref,
            config,
            name=name,
        )
        if stored is not None:
            return _BranchToCheckOut.from_change_request_checkout(stored)
    ref_url = ref if isinstance(ref, ChangeRequestUrl) else None
    candidates = providers.resolve_required_providers(project, config, ref_url=ref_url)
    # Reject a URL targeting a different provider before running the CLI.
    if (
        ref_url is not None
        and len(candidates) == 1
        and ref_url.provider != candidates[0].name
    ):
        provider = candidates[0]
        msg = (
            f"{ref_url.repository} is not this project's repository on "
            f"{provider.display_name}"
        )
        raise GitWtError(msg)
    provider, source = providers.run_provider_with_fallback(
        candidates,
        lambda p: p.view_change_request(project.main, ref),
    )
    url = provider.parse_url(source.url)
    if url is None:
        msg = (
            f"{provider.cli_name} gave an unexpected {provider.terms.noun} URL: "
            f"{source.url!r}"
        )
        raise GitWtError(msg)
    # Reject a URL whose host/repo differs from this project's repository.
    if ref_url is not None and ref_url.identity != url.identity:
        msg = (
            f"{ref_url.repository} is not this project's repository on "
            f"{provider.display_name} ({url.repository}); to use another, "
            f"run in main/: {provider.set_default_repo_hint}"
        )
        raise GitWtError(msg)
    # Re-check local branches by resolved canonical URL (handles fork head labels).
    stored = _find_stored_change_request_checkout(project, cr_by_branch, url, config)
    if stored is not None:
        return _BranchToCheckOut.from_change_request_checkout(stored)
    branch = change_requests.branch_name(
        source.number,
        source.author,
        source.head_ref,
        source.head_owner,
        prefix=provider.terms.prefix,
    )
    if git.branch_exists_local(project.main, branch):
        msg = (
            f"branch {branch!r} already exists and does not hold "
            f"{provider.terms.noun} {provider.terms.symbol}{source.number}"
        )
        raise GitWtError(msg)
    return _BranchToCheckOut(
        branch,
        source.number,
        provider.terms,
        provider,
        source,
        source.head_owner if source.from_fork else None,
    )


# Before calling the provider CLI, git-wt checks if a local branch was already
# fetched for this PR/MR number to skip the network call; narrow matches here.
def _match_local_branches_by_provider_and_hint(
    project: Project,
    config: ProjectConfig,
    found: list[ChangeRequestCheckout],
    name: str | None,
) -> list[ChangeRequestCheckout]:
    """Filter stored numbered checkouts by project provider and input hint."""
    # Drop stored checkouts belonging to another provider when the repo picks one.
    allowed = providers.detected_provider_names(project, config)
    if allowed is not None:
        found = [checkout for checkout in found if checkout.provider in allowed]
    if not found or name is None:
        return found
    # Exact branch name resolves collisions when several branches hold the number.
    if len(found) > 1:
        exact = [checkout for checkout in found if checkout.branch == name]
        if exact:
            return exact
    # On opaque or multi-provider repos, apply an explicit `pr-`/`mr-` prefix hint.
    hint = change_requests.infer_provider_from_number_ref(name)
    if hint is not None and (allowed is None or len(allowed) > 1):
        return [checkout for checkout in found if checkout.provider == hint]
    return found


def _find_stored_change_request_checkout(
    project: Project,
    cr_by_branch: Mapping[str, ChangeRequestCheckout],
    ref: ChangeRequestRef,
    config: ProjectConfig,
    *,
    name: str | None = None,
) -> ChangeRequestCheckout | None:
    """Return the checkout of ``ref`` on an existing branch, if there is one.

    Several such branches, as ``git branch -c`` makes, are an error.
    """
    found = [
        checkout
        for checkout in cr_by_branch.values()
        if ref.matches(checkout)
        and git.branch_exists_local(project.main, checkout.branch)
    ]
    if isinstance(ref, ChangeRequestNumber) and found:
        found = _match_local_branches_by_provider_and_hint(project, config, found, name)
    if len(found) > 1:
        branches = ", ".join(checkout.branch for checkout in found)
        msg = (
            f"several branches hold "
            f"{_describe_change_request_ref(project, config, ref)}: {branches}"
        )
        raise GitWtError(msg)
    return found[0] if found else None


def require_place_and_branch_free(
    project: Project,
    path: Path,
    branch: str | None,
    cr_number: int | None = None,
    cr_terms: ProviderTerms = GITHUB_TERMS,
) -> Worktree | None:
    """Raise unless a new worktree for ``branch`` can go at ``path``.

    Return the entry git still lists at ``path`` under ``worktrees/`` for a
    worktree deleted by hand, for the caller to drop; outside ``worktrees/``, such
    an entry is an error, and so is one whose submodule repositories hold commits
    no remote has. For ``cr_number``, an error about a worktree in the way names
    the switch to it. With ``branch`` ``None``, only ``path`` is checked.
    """
    existing = list_worktrees(project, include_main=True)
    # Path taken: `git-wt add login` twice -> error.
    if path.exists(follow_symlinks=False):
        holder = worktree_at_path(project, path, existing)
        msg = f"worktree path already exists: {path}"
        # Empty folder git doesn't list, as an interrupted create leaves -> name it.
        if holder is None and not path.is_symlink() and _missing_or_empty(path):
            rmdir = f"rmdir {console.shell_path(path)}"
            msg = f"{msg}; if no git-wt command is using it, remove it: {rmdir}"
        else:
            msg = f"{msg}{_switch_hint(project, holder, branch, cr_number, cr_terms)}"
        raise GitWtError(msg)
    # Worktree at the path deleted by hand -> the caller drops its stale entry.
    stale = worktree_at_path(project, path, existing)
    if stale is not None and _detached_commits(project, stale):
        save = f"git branch <name> {stale.head}"
        # Missing task folder worktree, deleted or moved with its folder -> error.
        if project.worktree_name(path) is None:
            msg = (
                f"{_missing_message(project, path)}; before removing it, save its "
                f"detached commits with: {save}"
            )
        else:
            msg = (
                f"deleted worktree {path} has detached commits on no branch or "
                f"remote; save them with: {save}"
            )
        raise GitWtError(msg)
    if stale is not None and project.worktree_name(path) is None:
        raise GitWtError(_missing_message(project, path))
    if stale is not None:
        # Refuses to let the caller drop the stale entry while its submodule
        # repositories hold commits no remote has: dropping the entry deletes the
        # repositories git keeps for the worktree.
        drop_command = _drop_entry_command(project, stale.path)
        submodules.validate_submodules_with_unpushed_commits(
            project,
            stale.path,
            deleting_worktree=True,
            fix_hint=f"push them, or delete them with: {drop_command}",
        )
    if branch is None:
        return stale
    # Branch busy: `feat/login` is already checked out in another worktree -> error.
    busy = next(
        (wt for wt in existing if wt.branch == branch and wt != stale),
        None,
    )
    if busy is not None:
        msg = f"branch {branch!r} is already checked out at {busy.path}"
        if not busy.path.exists():
            msg = f"{msg}; {_missing_hint(project, busy.path)}"
        else:
            msg = f"{msg}{_switch_hint(project, busy, branch, cr_number, cr_terms)}"
        raise GitWtError(msg)
    return stale


def _switch_hint(
    project: Project,
    holder: Worktree | None,
    branch: str | None,
    cr_number: int | None,
    cr_terms: ProviderTerms = GITHUB_TERMS,
) -> str:
    """Return what an error about ``holder``, a worktree in the way, ends with.

    The hint names ``git-wt switch <prefix>-<N>`` when that reaches ``holder``: a
    worktree outside main/ on ``branch``, the branch of change request ``cr_number``.
    Otherwise it is empty.
    """
    if (
        cr_number is None
        or holder is None
        or holder.branch != branch
        or holder.path.resolve() == project.main.resolve()
    ):
        return ""
    name = change_requests.worktree_id(cr_number, prefix=cr_terms.prefix)
    return f"; switch to it with: git-wt switch {name}"


def _missing_or_empty(path: Path) -> bool:
    """Return whether ``path`` is missing, or an empty folder."""
    try:
        return not any(path.iterdir())
    except FileNotFoundError:
        return True
    except OSError:
        return False


def _make_empty_worktree_folder(project: Project, path: Path) -> None:
    """Make the empty folder the new worktree goes in; one already there is an error.

    When the folder can't be made, the empty folders made above it go again.
    """
    try:
        path.mkdir(parents=True)
    except FileExistsError:
        if path.exists(follow_symlinks=False):
            msg = f"worktree path already exists: {path}"
            raise GitWtError(msg) from None
        _prune_empty_parents(project, path)
        msg = f"cannot create {path}: a folder above it is not a directory"
        raise GitWtError(msg) from None
    except OSError as exc:
        _prune_empty_parents(project, path)
        msg = f"cannot create {path}: {exc.strerror}"
        raise GitWtError(msg) from exc


class _BranchAddMode(Enum):
    """How ``_apply_branch_add_plan`` adds a worktree for a non-PR branch."""

    EXISTING = auto()
    TRACKING = auto()
    NEW_FROM_ORIGIN_HEAD = auto()


@dataclass(frozen=True)
class _BranchAddPlan:
    """Validated plan for adding a non-PR worktree."""

    mode: _BranchAddMode
    remote_ref: str | None = None


def _drop_stale_after_branch_check(
    main: Path,
    target: _BranchToCheckOut,
    stale: Worktree | None,
    *,
    branch_existed: bool,
    source_type: BranchSourceType,
) -> _BranchAddPlan | None:
    """Validate the branch plan before dropping ``stale``; return any plan."""
    if stale is None:
        return None
    plan = (
        _plan_branch_add(
            main,
            target.branch,
            branch_existed=branch_existed,
            source_type=source_type,
        )
        if target.source is None
        else None
    )
    git.worktree_remove(main, stale.path)
    return plan


def _plan_branch_add(
    main: Path,
    branch: str,
    *,
    branch_existed: bool,
    source_type: BranchSourceType,
) -> _BranchAddPlan:
    """Validate and choose how to create the worktree for ``branch``.

    A new branch, by the remotes that have it and ``source_type``:

        one remote, REMOTE or ANY  -> tracks that remote's branch
        one remote, LOCAL          -> error   (pass --remote)
        several remotes            -> error
        no remote, LOCAL or ANY    -> starts at origin/HEAD
        no remote, REMOTE          -> error   (names close remote branches)

    Origin is fetched first, except under ``BranchSourceType.REMOTE``, for which
    ``_branch_to_check_out`` already fetched every remote.
    """
    if branch_existed:
        return _BranchAddPlan(_BranchAddMode.EXISTING)
    # Refreshes origin's refs for the remote check and origin/HEAD below
    if source_type is not BranchSourceType.REMOTE:
        logger.info("fetching origin")
        git.fetch(main)
    remotes = git.remote_branches(main, branch)
    if len(remotes) > 1:
        msg = f"branch {branch!r} exists on several remotes ({', '.join(remotes)})"
        raise GitWtError(msg)
    if remotes:
        if source_type is BranchSourceType.LOCAL:
            msg = f"{remotes[0]} exists; pass --remote to check it out"
            raise GitWtError(msg)
        return _BranchAddPlan(_BranchAddMode.TRACKING, remotes[0])
    if source_type is BranchSourceType.REMOTE:
        raise GitWtError(_no_remote_has_branch_message(main, branch))
    _require_origin_head(main)
    return _BranchAddPlan(_BranchAddMode.NEW_FROM_ORIGIN_HEAD)


def _apply_branch_add_plan(
    main: Path,
    path: Path,
    branch: str,
    plan: _BranchAddPlan,
) -> None:
    """Execute a validated ``_BranchAddPlan`` to create the worktree at ``path``."""
    if plan.mode is _BranchAddMode.EXISTING:
        logger.info("adding worktree %s for existing branch %s", path, branch)
        git.worktree_add_existing(main, path, branch)
        return
    if plan.mode is _BranchAddMode.TRACKING and plan.remote_ref is not None:
        start = plan.remote_ref
        logger.info("adding worktree %s for branch %s tracking %s", path, branch, start)
        git.worktree_add_tracking(main, path, branch, f"refs/remotes/{start}")
        return
    logger.info("adding worktree %s for new branch %s from origin/HEAD", path, branch)
    # Starts the new local branch at the freshly fetched tip of the remote's
    # default branch, with no upstream.
    git.worktree_add_new(main, path, branch, "refs/remotes/origin/HEAD")
    console.note(f"created new branch {branch!r} from origin/HEAD; no remote has it")


def _require_tracking(main: Path, branch: str) -> None:
    """Raise unless the local ``branch`` tracks the branch of that name on a remote."""
    tracked = {f"refs/remotes/{remote}/{branch}" for remote in git.remotes(main)}
    if git.upstream(main, branch) not in tracked:
        # Suggests dropping --remote only for a name with a slash: without --remote,
        # a bare name goes through the template and names another branch.
        fix_hint = "delete it"
        if naming.has_slash(branch):
            fix_hint += ", or drop --remote"
        msg = (
            f"local branch {branch!r} does not track a remote branch {branch!r}; "
            f"{fix_hint}"
        )
        raise GitWtError(msg)


def _no_remote_has_branch_message(main: Path, branch: str) -> str:
    """Return the error for ``branch`` on no remote, naming close remote branches.

    A remote branch is close when either name ends with ``/`` followed by the
    other:

        team/feat, origin has feat  -> no remote has branch 'team/feat';
                                       did you mean feat (origin)?
    """
    guesses = [
        f"{name} ({remote})"
        for remote, name in git.remote_branch_refs(main)
        if branch.endswith(f"/{name}") or name.endswith(f"/{branch}")
    ]
    msg = f"no remote has branch {branch!r}"
    if guesses:
        msg += f"; did you mean {', '.join(guesses[:3])}?"
    return msg


def _require_origin_head(main: Path) -> None:
    """Raise ``GitError`` unless ``origin/HEAD`` points at an existing branch."""
    problem = git.origin_head_problem(main)
    if problem is not None:
        msg = f"{problem}; {git.SET_HEAD_HINT}"
        raise GitError(msg)


def _checkout_and_record_change_request(
    project: Project,
    path: Path,
    branch: str,
    provider: RepoProvider,
    source: ChangeRequestView,
) -> None:
    """Check ``source`` out via ``provider`` on ``branch``, in a worktree at ``path``.

    The worktree starts with no files, so the provider's checkout is its only full
    one. The branch's git config then records the change request and commit.
    """
    logger.info(
        "adding worktree %s for %s %s%d on new branch %s",
        path,
        provider.terms.noun,
        provider.terms.symbol,
        source.number,
        branch,
    )
    git.worktree_add_detached(project.main, path)
    provider.checkout_change_request(path, source.number, branch)
    tip = git.branch_tip(project.main, branch)
    if tip is None:
        msg = (
            f"{provider.cli_name} {provider.terms.prefix} checkout "
            f"did not create branch {branch!r}"
        )
        raise GitWtError(msg)
    label = change_requests.head_label(
        source.head_ref,
        source.head_owner,
        from_fork=source.from_fork,
    )
    change_requests.record_checkout(project.main, branch, source.url, label, tip)
    if source.repo_id is not None and source.repo_id:
        change_requests.record_checkout_project_id(project.main, branch, source.repo_id)


def _set_up_from_main_and_run_hooks(
    project: Project,
    config: ProjectConfig,
    path: Path,
    branch: str | None,
    *,
    run_hooks: bool,
) -> None:
    """Set up the worktree at ``path`` from main/, then run the post_create hooks.

    submodule lib, checked out in main/              -> lib checked out in path
    manifest copy [".env"], .env untracked in main/  -> .env copied into path
    run_hooks=True                                   -> post_create runs in path
    run_hooks=False                                  -> no hooks run
    A failing hook raises ``HookError``.
    """
    submodules.check_out_from_main(project, path, branch)
    copied = manifest.copy(manifest.resolve(project, config), path)
    logger.info("copied %d manifest file(s) into %s", len(copied), path)
    if copied:
        console.ok(f"Copied {len(copied)} local file(s) from main/")
    if run_hooks:
        hooks.run("post_create", config.post_create, HookContext(project, path, branch))


def _rollback(
    project: Project,
    path: Path,
    branch: str,
    *,
    delete_branch: bool,
) -> None:
    """Remove whatever a failed ``create`` left: worktree, directory, new branch."""
    registered = worktree_at_path(project, path)
    leftover_branch = delete_branch and git.branch_exists_local(project.main, branch)
    made = registered is not None or not _missing_or_empty(path)
    what = " and ".join(
        part for part, left in (("worktree", made), ("branch", leftover_branch)) if left
    )
    if what:
        console.fail(f"Rolling back: removing the new {what}")
    if registered is not None:
        try:
            git.worktree_remove(project.main, registered.path, locked=True)
        except GitError as exc:
            console.warn(f"rollback could not remove {path}: {exc}")
    shutil.rmtree(path, ignore_errors=True)
    leftover = worktree_at_path(project, path) if registered else None
    if leftover is not None:
        try:
            git.worktree_remove(project.main, leftover.path, locked=True)
        except GitError as exc:
            console.warn(f"rollback could not drop the entry for {path}: {exc}")
    if leftover_branch:
        try:
            git.branch_delete(project.main, branch)
        except GitError as exc:
            console.warn(f"rollback could not delete branch {branch!r}: {exc}")
    _prune_empty_parents(project, path)


def setup(project: Project, config: ProjectConfig, wt: Worktree) -> None:
    """Set up ``wt``, which an agent created, as ``create`` does, then run post_create.

    Its submodules are checked out and main/'s local-only files copied in.
    """
    logger.info("setting up worktree %s (branch %s)", wt.path, wt.label)
    _set_up_from_main_and_run_hooks(project, config, wt.path, wt.branch, run_hooks=True)


def run_skipped_hooks(
    project: Project,
    config: ProjectConfig,
    created: CreatedWorktree,
) -> None:
    """Run the post_create hooks ``create`` skipped; a failure only warns."""
    ctx = HookContext(project, created.path, created.branch)
    hooks.run_tolerant(
        "post_create",
        config.post_create,
        ctx,
        note="the worktree stays",
    )


@dataclass(frozen=True)
class RemovalOptions:
    """How ``remove`` treats local work.

    Attributes:
        force: Remove a worktree even with local changes.
        keep_unpushed: Refuse to delete a branch with commits that are on no remote
            and in no merged pull/merge request (answered by the project's provider
            CLI when installed); a change request's branch also passes when those
            commits stop at the commit checked out, or are in its change request.
            Also refuse to remove a detached HEAD with commits that are on no branch
            or remote, or a submodule with commits that are on no remote and that
            main/'s copy does not hold on any branch, tag, or other ref.
        branch_merged: Whether the branch's commits are known to be in a merged
            pull/merge request, which skips the branch check of ``keep_unpushed``.
        branch: The branch to delete. By default, the one the worktree's path
            under ``worktrees/`` names, or, elsewhere, the branch checked out there
            when git-wt made it for that worktree.
        run_hooks: Whether to run the pre_remove hooks.

    """

    force: bool = False
    keep_unpushed: bool = True
    branch_merged: bool = False
    branch: str | None = None
    run_hooks: bool = True

    @classmethod
    def from_cli_flags(cls, *, force: bool, no_hooks: bool) -> Self:
        """Return the options that ``--force`` and ``--no-hooks`` ask for.

        neither flag  -> keep unpushed commits, run the pre_remove hooks
        --force       -> also remove local changes and unpushed commits
        --no-hooks    -> skip the pre_remove hooks
        """
        return cls(force=force, keep_unpushed=not force, run_hooks=not no_hooks)


@dataclass(frozen=True)
class RemovedWorktree:
    """Outcome of ``remove``.

    Attributes:
        path: The removed worktree's folder.
        branch: The deleted branch, or ``None`` when none was deleted.
        moved_to: Where git-wt went when it was inside the worktree: the task
            folder for a task's worktree, else main/; ``None`` when it was outside.

    """

    path: Path
    branch: str | None
    moved_to: Path | None

    def report_removed(self) -> None:
        """Print the line that reports this removal.

        branch deleted  -> Removed <path> and branch u/dana/login
        branch kept     -> Removed <path>
        """
        branch = f" and branch {self.branch}" if self.branch is not None else ""
        console.ok(f"Removed {console.tilde_path(self.path)}{branch}")


def remove(
    project: Project,
    config: ProjectConfig,
    wt: Worktree,
    removal: RemovalOptions,
) -> RemovedWorktree:
    """Remove ``wt`` and its branch, unless that would lose work ``removal`` keeps."""
    logger.info("removing worktree %s (branch %s)", wt.path, wt.label)
    # Worktree locked with `git worktree lock` -> error before any hook runs.
    if wt.locked:
        unlock = f"git worktree unlock {console.shell_path(wt.path)}"
        msg = f"{wt.path} is locked; run: {unlock}"
        raise GitError(msg)
    member_of = task.worktree_task(project, wt.path)
    home = project.main if member_of is None else member_of.path
    branch = removal.branch or _own_branch(project, wt)
    # Uncommitted edits in `worktrees/feat/login` -> error unless --force.
    _refuse_local_changes(wt, removal)
    recheck_local_changes = False
    # Submodule `lib` has commits no remote has -> error unless --force.
    if removal.keep_unpushed:
        submodules.validate_submodules_with_unpushed_commits(
            project,
            wt.path,
            deleting_worktree=True,
            fix_hint="push them, or pass --force to delete them",
        )
    # `feat/login` has commits no remote has -> error unless --force or merged.
    if (
        branch is not None
        and removal.keep_unpushed
        and not removal.branch_merged
        and git.has_unpushed_commits(project.main, branch)
    ):
        _require_branch_commits_exist_remotely(project, config, branch)
        recheck_local_changes = True
    # Detached HEAD has commits no branch or remote has -> error unless --force.
    if removal.keep_unpushed and _detached_commits(project, wt):
        msg = (
            f"{wt.path} has detached commits that are on no branch or remote; "
            "create a branch for them, or pass --force to delete them"
        )
        raise GitWtError(msg)
    # Worktree dir present -> run the pre_remove hook; a failing hook only warns.
    if removal.run_hooks and config.pre_remove and wt.path.is_dir():
        hooks.run_tolerant(
            "pre_remove",
            config.pre_remove,
            HookContext(project, wt.path, wt.branch),
            note="removal continues",
        )
        recheck_local_changes = True
    # Edits made since the first check, as by a pre_remove hook -> error unless
    # --force.
    if recheck_local_changes:
        _refuse_local_changes(wt, removal)
    # Shell is inside `worktrees/feat/login` -> step out to `main/` (or to the
    # task folder for a task's worktree) first.
    moved_to = leave(wt.path, home)
    # Removes the worktree, present or deleted by hand. git removes one that has
    # submodules only with --force, which git.worktree_remove always passes; the
    # checks above already refused local changes and commits that would be lost.
    git.worktree_remove(project.main, wt.path)
    # Branch git-wt created for the worktree -> delete it too.
    if branch is not None:
        git.branch_delete(project.main, branch)
        logger.info("deleted branch %s", branch)
    # Worktree had `hotfix` checked out, not its own `feat/login` -> keep `hotfix`.
    if wt.branch is not None and wt.branch != branch:
        console.note(f"kept branch {wt.branch!r}, which was checked out there")
    _prune_empty_parents(project, wt.path)
    logger.info("removed worktree %s", wt.path)
    return RemovedWorktree(wt.path, branch, moved_to)


def _refuse_local_changes(wt: Worktree, removal: RemovalOptions) -> None:
    """Raise ``GitError`` when ``wt`` has local changes, unless ``removal.force``.

    A worktree whose folder is gone has none.
    """
    if not removal.force and wt.path.is_dir() and git.has_local_changes(wt.path):
        msg = f"{wt.path} has local changes; commit or stash them, or pass --force"
        raise GitError(msg)


def _own_branch(project: Project, wt: Worktree) -> str | None:
    """Return the existing branch git-wt made ``wt`` for, or ``None``.

    Under ``worktrees/`` the path names it, unless another worktree has it checked
    out. Elsewhere it is the branch ``wt`` has checked out, when ``create`` made it
    for a task worktree and ``wt`` is still in a task folder.

    worktrees/u/dana/login                    -> u/dana/login
    tasks/fix-login/api on u/dana/fix-login   -> u/dana/fix-login   (marked)
    tasks/fix-login/api on a branch you made  -> None
    scratch/wt on u/dana/fix-login            -> None   (not in a task folder)
    """
    branch = project.worktree_name(wt.path)
    if branch is None:
        made = task.is_in_task_folder(wt.path) and task.is_task_branch(
            project,
            wt.branch,
        )
        return wt.branch if made else None
    if not git.branch_exists_local(project.main, branch):
        return None
    if branch != wt.branch and any(
        other.branch == branch for other in list_worktrees(project, include_main=True)
    ):
        return None
    return branch


def _require_branch_commits_exist_remotely(
    project: Project,
    config: ProjectConfig,
    branch: str,
) -> None:
    """Raise unless the commits of ``branch`` that no remote has exist remotely.

    A change request's branch passes when they stop at the commit checked out, or
    are in its change request; any other branch when they are in a merged change
    request.
    """
    tip = git.branch_tip(project.main, branch)
    checkout = change_request_checkouts(project).get(branch)
    if checkout is None:
        candidates = providers.resolve_optional_providers(project, config)
        if _branch_tip_in_change_requests(
            branch,
            tip,
            candidates,
            lambda provider: provider.merged_change_requests(
                project.main,
                [branch],
                timeout=MERGED_PR_TIMEOUT,
            ).get(branch, []),
            merged=True,
        ):
            return
        msg = (
            f"branch {branch!r} has commits that are on no remote; "
            "push them, or pass --force to delete them"
        )
        raise GitWtError(msg)
    if _change_request_commits_exist_remotely(project, config, checkout, tip):
        return
    terms = checkout.terms
    msg = (
        f"branch {branch!r} has commits that are not in {terms.noun} "
        f"{terms.symbol}{checkout.number} or on any remote; "
        "pass --force to delete them"
    )
    raise GitWtError(msg)


def leave(path: Path, home: Path) -> Path | None:
    """Move this process from ``path`` to ``home``; return ``home`` if it was inside."""
    try:
        cwd = comparable_path(Path.cwd())
    except OSError:
        os.chdir(home)
        return None
    if not cwd.is_relative_to(comparable_path(path)):
        return None
    os.chdir(home)
    return home


@dataclass(frozen=True)
class PulledChangeRequest:
    """Outcome of ``pull``.

    Attributes:
        number: The change request's number.
        before: The commit the branch pointed at before, or ``None`` when the branch
            did not exist.
        after: The commit the branch points at now.
        terms: Provider-native terms for reporting the checkout.

    """

    number: int
    before: str | None
    after: str
    terms: ProviderTerms = GITHUB_TERMS

    @property
    def worktree_id(self) -> str:
        """Return the provider-native worktree ID (``pr-<N>`` or ``mr-<N>``)."""
        return change_requests.worktree_id(self.number, prefix=self.terms.prefix)


def _resolve_provider_for_recorded_checkout(
    config: ProjectConfig,
    checkout: ChangeRequestCheckout,
) -> RepoProvider:
    """Return the provider for ``checkout``, refusing disabled or mismatched config."""
    providers.require_provider_enabled(config)
    if config.provider not in {DEFAULT_PROVIDER, checkout.provider}:
        msg = (
            f"branch {checkout.branch!r} holds a {checkout.terms.noun} on "
            f"{checkout.provider}, but provider.type is {config.provider!r} "
            "in git-wt.toml"
        )
        raise GitWtError(msg)
    provider = providers.provider_by_name(checkout.provider)
    if provider is None:
        msg = f"unsupported repository provider {checkout.provider!r}"
        raise GitWtError(msg)
    return provider


def _require_clean_worktree_for_pull(worktree_path: Path) -> None:
    """Raise ``GitError`` when ``worktree_path`` has local edits."""
    if git.has_local_changes(worktree_path):
        msg = (
            f"{worktree_path} has local changes; commit or stash them, "
            "or pass --force to discard them"
        )
        raise GitError(msg)


def pull(
    project: Project,
    config: ProjectConfig,
    wt: Worktree,
    *,
    force: bool,
) -> PulledChangeRequest:
    """Bring ``wt``, a change request's worktree, to its latest head.

    The provider resets the branch there, so commits the author added and commits
    the author rewrote come through alike. Unless ``force``, local changes, commits
    on no remote that are kept neither at the checkout nor in the change request,
    and commits in its checked-out submodules that are on no remote and that
    main/'s copy holds on no ref, stop it. The new commit becomes the recorded
    checkout, and each submodule moves to the commit the new head pins it to.
    """
    checkout = (
        None if wt.branch is None else change_request_checkouts(project).get(wt.branch)
    )
    if checkout is None:
        terms = providers.provider_terms_for_project(project, config)
        msg = f"branch {wt.label!r} holds no {terms.noun}; run git pull in its worktree"
        raise GitWtError(msg)
    provider = _resolve_provider_for_recorded_checkout(config, checkout)
    if not wt.path.is_dir():
        msg = f"{wt.path} no longer exists"
        raise GitWtError(msg)
    branch = checkout.branch
    before = git.branch_tip(project.main, branch)
    # Non-force pull: reject local edits and unpushed commits absent from the PR/MR.
    if not force:
        _require_clean_worktree_for_pull(wt.path)
    recheck_local_changes = False
    if not force and git.has_unpushed_commits(project.main, branch):
        if not _change_request_commits_exist_remotely(
            project,
            config,
            checkout,
            before,
        ):
            msg = (
                f"branch {branch!r} has commits past its checkout; "
                "pass --force to discard them"
            )
            raise GitWtError(msg)
        recheck_local_changes = True
    if force:
        paths_checked_out_before: Collection[str] = submodules.checked_out_paths(
            wt.path,
        )
    else:
        submodule_name_to_path = submodules.checked_out(wt.path)
        submodules.validate_submodules_with_unpushed_commits(
            project,
            wt.path,
            submodule_name_to_path,
            fix_hint="push them, or pass --force to discard them",
        )
        paths_checked_out_before = submodule_name_to_path.values()
    # Re-check dirty files after the provider network lookup before running checkout.
    if recheck_local_changes:
        _require_clean_worktree_for_pull(wt.path)
    provider.checkout_change_request(wt.path, checkout.number, branch, force=True)
    after = git.branch_tip(project.main, branch)
    if after is None:
        msg = (
            f"{provider.cli_name} {provider.terms.prefix} checkout "
            f"left no branch {branch!r}"
        )
        raise GitWtError(msg)
    change_requests.record_checkout_oid(project.main, branch, after)
    submodules.sync(
        project,
        wt.path,
        branch,
        paths_checked_out_before,
        force=force,
    )
    logger.info(
        "pulled %s %s%d onto %s: %s",
        checkout.terms.noun,
        checkout.terms.symbol,
        checkout.number,
        branch,
        after,
    )
    return PulledChangeRequest(checkout.number, before, after, checkout.terms)


# Guards non-force remove/pull when a fork PR/MR branch has no tracking ref.
def _change_request_commits_exist_remotely(
    project: Project,
    config: ProjectConfig,
    checkout: ChangeRequestCheckout,
    tip: str | None,
) -> bool:
    """Return whether the commits of ``checkout``'s branch, at ``tip``, exist remotely.

    They do when they stop at the commit checked out, or are in the change request.
    """
    # Fast path: no unpushed commits past the originally checked-out commit.
    if change_request_branch_untouched(project, checkout, tip):
        return True
    # Query the checkout's own provider to see if tip is already on the PR/MR.
    candidates = tuple(
        candidate
        for candidate in providers.resolve_optional_providers(
            project,
            config,
            ref_url=checkout.url,
        )
        if candidate.name == checkout.provider
    )
    return _branch_tip_in_change_requests(
        checkout.branch,
        tip,
        candidates,
        lambda provider: provider.change_requests_for_checkouts(
            project.main,
            [checkout],
            timeout=MERGED_PR_TIMEOUT,
        ).values(),
        merged=False,
    )


def change_request_branch_untouched(
    project: Project,
    checkout: ChangeRequestCheckout,
    tip: str | None,
) -> bool:
    """Return whether the branch, at ``tip``, has nothing past ``checkout``.

    Commits a remote has do not count.
    """
    if checkout.oid is None:
        return False
    return tip == checkout.oid or not git.has_unpushed_commits(
        project.main,
        checkout.branch,
        checkout.oid,
    )


def _branch_tip_in_change_requests(
    branch: str,
    tip: str | None,
    candidates: Sequence[RepoProvider],
    lookup: Callable[[RepoProvider], Iterable[ChangeRequestCommits]],
    *,
    merged: bool,
) -> bool:
    """Return whether one of the change requests ``lookup`` returns holds ``tip``.

    Returns ``False`` when ``branch`` has no ``tip``, without an available
    provider, and with a warning when the provider cannot answer.
    """
    if tip is None or not candidates:
        return False

    def warn_provider_lookup_failure(provider: RepoProvider, exc: GitWtError) -> None:
        label = f"merged {provider.terms.plural}" if merged else provider.terms.plural
        console.warn(f"{label} not checked for {branch!r}: {exc}")

    outcome = providers.try_provider_with_fallback(
        candidates,
        lookup,
        on_error=warn_provider_lookup_failure,
    )
    if outcome is None:
        return False
    provider, items = outcome
    found = providers.find_change_request_containing_commit(items, tip)
    if found is None:
        return False
    what = f"merged {provider.terms.noun}" if merged else provider.terms.noun
    console.note(
        f"branch {branch!r} is in {what} {provider.terms.symbol}{found.number}",
    )
    return True


def _detached_commits(project: Project, wt: Worktree) -> bool:
    """Return whether ``wt``'s detached HEAD has commits no branch or remote has."""
    return (
        wt.branch is None
        and wt.head is not None
        and git.has_unreferenced_commits(project.main, wt.head)
    )


def _missing_message(project: Project, path: Path) -> str:
    """Return the error for the missing worktree git lists at ``path``."""
    return f"git still lists a worktree at {path}; {_missing_hint(project, path)}"


def _missing_hint(project: Project, path: Path) -> str:
    """Return how to fix the missing worktree git lists at ``path``."""
    drop = _drop_entry_command(project, path)
    return (
        "it is missing; if it moved, run `git-wt repair` in it; if it was "
        f"deleted, run: {drop}"
    )


def _drop_entry_command(project: Project, path: Path) -> str:
    """Return the command that drops git's entry for the worktree at ``path``.

    worktrees/feat  -> git -C ~/code/app/main worktree remove ~/code/app/worktrees/feat
    """
    main = console.shell_path(project.main)
    return f"git -C {main} worktree remove {console.shell_path(path)}"


def _prune_empty_parents(project: Project, path: Path) -> None:
    """Remove empty directories left between ``path`` and ``worktrees/``."""
    top = project.worktrees_dir.resolve()
    parent = path.resolve().parent
    try:
        cwd = Path.cwd().resolve()
    except OSError:
        cwd = None
    while parent not in {top, cwd} and parent.is_relative_to(top):
        # A folder a failed create never made -> look further up. Before Python
        # 3.14, exists() raises for a name too long instead of returning False.
        try:
            present = parent.exists(follow_symlinks=False)
        except OSError:
            present = False
        if present:
            try:
                parent.rmdir()
            except OSError:
                return
        parent = parent.parent
