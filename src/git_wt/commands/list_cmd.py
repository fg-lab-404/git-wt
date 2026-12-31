# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt list``: show every worktree with its branch, changes, and PR/MR."""

import time
from collections.abc import Callable, Container, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor

import click

from git_wt import console, providers, task, worktree
from git_wt.change_requests import ChangeRequestCheckout, ProviderTerms
from git_wt.config import ProjectConfig, load_project_config
from git_wt.errors import ConfigError, GitWtError, UnsupportedRemoteError
from git_wt.external_clis import git
from git_wt.project import Project, find_project
from git_wt.providers import (
    ChangeRequestState,
    ChangeRequestStatus,
    ChecksState,
    LookupResult,
    RepoProvider,
    ReviewDecision,
)
from git_wt.worktree import Worktree

PR_TIMEOUT = 5.0
CHECK_MARKS = {
    ChecksState.PASSING: console.CHECK,
    ChecksState.FAILING: console.CROSS,
    ChecksState.PENDING: console.PENDING,
}


# git-wt list
#   Prints one row per worktree: the name switch and remove take (or its path from
#   the project root when no name reaches it), the branch, local changes, and a
#   pull/merge request looked up with the project's provider: the one a checkout
#   holds, else the branch's newest. A branch with no PR/MR reads pushed when a
#   remote has a branch of its name, else local. A row the provider cannot answer
#   reads unknown, and a warning says why. Task folder worktrees follow under
#   Tasks, with each one's path after its name (- when no name reaches it).
@click.command("list")
def cli() -> None:
    """List worktrees, branches, changes, and PRs/MRs.

    Changes count +staged, ~modified, and ?untracked files, or say clean.

    Pull/merge request checks are ✓ passing, ✗ failing, or ● pending. A row the
    provider cannot answer reads unknown. A branch with no pull/merge request
    reads pushed when a remote has a branch of its name, else local.

    Worktrees in task folders follow under Tasks, each with its path.

    In zsh, tab completion of worktree names shows the same rows without the
    pull/merge request column.
    """
    project = find_project()
    worktrees = worktree.list_worktrees(project)
    if not worktrees:
        console.echo(worktree.NO_WORKTREES)
        return
    config, template = _load_project_config_or_defaults(project)
    worktree_ids, change_rows, pushed, cr_lookup = _collect_worktree_listing_data(
        project,
        config,
        worktrees,
        template,
    )
    worktree_rows: list[tuple[str, ...]] = []
    task_rows: list[tuple[str, ...]] = []
    for wt, change_row in zip(worktrees, change_rows, strict=True):
        cell = _format_change_request_column(cr_lookup, pushed, wt.branch)
        if task.worktree_task(project, wt.path) is None:
            worktree_rows.append(
                (_worktree_id_or_path(project, worktree_ids, wt), *change_row, cell),
            )
        else:
            worktree_id = worktree_ids.get(wt, ("-",))[0]
            task_rows.append(
                (worktree_id, console.tilde_path(wt.path), *change_row, cell),
            )
    for line in console.align_columns_for_display(sorted(worktree_rows)):
        console.echo(line)
    if task_rows:
        if worktree_rows:
            console.echo()
        console.echo("Tasks")
        for line in console.align_columns_for_display(sorted(task_rows)):
            console.echo(line)
    if cr_lookup is not None:
        provider, result = cr_lookup
        if result.problem:
            console.warn(f"{provider.terms.plural} unknown: {result.problem}")


def _collect_worktree_listing_data(
    project: Project,
    config: ProjectConfig,
    worktrees: Sequence[Worktree],
    template: str | None,
) -> tuple[
    dict[Worktree, tuple[str, ...]],
    list[tuple[str, str]],
    set[str],
    tuple[RepoProvider, LookupResult[str, ChangeRequestStatus]] | None,
]:
    """Collect worktree IDs, status counts, pushed branches, and PR/MR lookup."""
    branches = [wt.branch for wt in worktrees if wt.branch is not None]
    candidates = (
        providers.resolve_optional_providers(project, config) if branches else ()
    )
    # No optional provider available: collect local worktree data synchronously.
    if not candidates:
        return (
            worktree.worktree_ids(project, worktrees, template),
            worktree.code_change_rows(worktrees),
            set(),
            None,
        )
    # Run the provider network lookup concurrently with local git status scans.
    with ThreadPoolExecutor(max_workers=1) as pool:
        lookup = pool.submit(
            _fetch_change_request_statuses,
            project,
            candidates,
            branches,
        )
        worktree_ids = worktree.worktree_ids(project, worktrees, template)
        change_rows = worktree.code_change_rows(worktrees)
        pushed = git.remote_branch_names(project.main)
    return worktree_ids, change_rows, pushed, lookup.result()


def _load_project_config_or_defaults(
    project: Project,
) -> tuple[ProjectConfig, str | None]:
    """Return ``(config, template)``; with a broken config, warn and use defaults."""
    try:
        config = load_project_config(project)
    except ConfigError as exc:
        console.warn(f"{exc}; names are shown in full")
        return ProjectConfig(), None
    return config, config.template


def _fetch_change_request_statuses(
    project: Project,
    candidates: Sequence[RepoProvider],
    branches: Sequence[str],
) -> tuple[RepoProvider, LookupResult[str, ChangeRequestStatus]] | None:
    """Return each branch's change request; ``None`` without a matching provider.

    A branch checked out from a change request is looked up by that number; any
    other branch gets the newest change request it heads, in any state.
    """
    cr_by_branch = worktree.change_request_checkouts(project)
    branches_without_recorded: list[str] = []
    recorded_checkouts: list[ChangeRequestCheckout] = []
    for branch in branches:
        if (checkout := cr_by_branch.get(branch)) is None:
            branches_without_recorded.append(branch)
        else:
            recorded_checkouts.append(checkout)

    def fetch_statuses_from_provider(
        provider: RepoProvider,
    ) -> LookupResult[str, ChangeRequestStatus]:
        return _query_provider_change_request_statuses(
            provider,
            project,
            branches_without_recorded,
            recorded_checkouts,
        )

    try:
        return providers.run_provider_with_fallback(
            candidates,
            fetch_statuses_from_provider,
        )
    except UnsupportedRemoteError:
        return None


def _query_provider_change_request_statuses(
    provider: RepoProvider,
    project: Project,
    branches_without_recorded: Sequence[str],
    recorded_checkouts: Sequence[ChangeRequestCheckout],
) -> LookupResult[str, ChangeRequestStatus]:
    """Query ``provider`` for branch and checkout statuses, resolving repo once."""
    recorded_branches = [checkout.branch for checkout in recorded_checkouts]
    # Single-kind fast paths: avoid an extra pre-flight repository call.
    if not recorded_checkouts:
        return _run_status_query_or_mark_unknown(
            lambda: provider.change_request_statuses_for_branches(
                project.main,
                branches_without_recorded,
                timeout=PR_TIMEOUT,
            ),
            branches_without_recorded,
        )
    if not branches_without_recorded:
        return _run_status_query_or_mark_unknown(
            lambda: provider.change_request_statuses_for_checkouts(
                project.main,
                recorded_checkouts,
                timeout=PR_TIMEOUT,
            ),
            recorded_branches,
        )
    # Mixed worktrees: resolve repository once and share remaining timeout across both.
    deadline = time.monotonic() + PR_TIMEOUT
    try:
        repo = provider.repository(project.main, timeout=PR_TIMEOUT)
    except UnsupportedRemoteError:
        raise
    except GitWtError as exc:
        all_branches = [*branches_without_recorded, *recorded_branches]
        return LookupResult({}, frozenset(all_branches), str(exc))
    remaining = max(deadline - time.monotonic(), 0.0)
    with ThreadPoolExecutor(max_workers=2) as pool:
        by_number = pool.submit(
            provider.change_request_statuses_for_checkouts,
            project.main,
            recorded_checkouts,
            timeout=remaining,
            repository=repo,
        )
        by_branch = pool.submit(
            provider.change_request_statuses_for_branches,
            project.main,
            branches_without_recorded,
            timeout=remaining,
            repository=repo,
        )
    return _combine_query_results(
        _run_status_query_or_mark_unknown(by_branch.result, branches_without_recorded),
        _run_status_query_or_mark_unknown(by_number.result, recorded_branches),
    )


def _run_status_query_or_mark_unknown(
    call: Callable[[], LookupResult[str, ChangeRequestStatus]],
    branches: Iterable[str],
) -> LookupResult[str, ChangeRequestStatus]:
    """Run ``call``, turning non-unsupported ``GitWtError`` into unknown rows."""
    try:
        return call()
    except UnsupportedRemoteError:
        raise
    except GitWtError as exc:
        return LookupResult({}, frozenset(branches), str(exc))


def _combine_query_results(
    first: LookupResult[str, ChangeRequestStatus],
    second: LookupResult[str, ChangeRequestStatus],
) -> LookupResult[str, ChangeRequestStatus]:
    """Return ``first`` and ``second`` as one; their problems are joined, each once."""
    problems = dict.fromkeys(
        problem for problem in (first.problem, second.problem) if problem
    )
    return LookupResult(
        first.found | second.found,
        first.unknown | second.unknown,
        "; ".join(problems),
    )


def _format_change_request_column(
    cr_lookup: tuple[RepoProvider, LookupResult[str, ChangeRequestStatus]] | None,
    pushed: Container[str],
    branch: str | None,
) -> str:
    """Return ``branch``'s change request cell.

    branch with PR #42, merged             -> "#42 merged"
    branch with MR !42, merged             -> "!42 merged"
    branch in lookup.unknown               -> "unknown"
    no change request, branch in pushed    -> "pushed"
    no change request, branch not pushed   -> "local"
    lookup or branch is None               -> ""   (no lookup ran, or detached)
    """
    # No provider lookup ran or detached HEAD: leave column empty.
    if cr_lookup is None or branch is None:
        return ""
    provider, result = cr_lookup
    # Provider could not answer for this branch.
    if branch in result.unknown:
        return "unknown"
    # Matched PR/MR found: format its number, state, checks, and review status.
    cr = result.found.get(branch)
    if cr is not None:
        return _format_change_request_status(cr, provider.terms)
    # No PR/MR for this branch: show whether a remote tracks it.
    return "pushed" if branch in pushed else "local"


def _format_change_request_status(
    cr: ChangeRequestStatus,
    terms: ProviderTerms,
) -> str:
    """Render ``cr`` as ``#N``/``!N`` and state, plus checks and review when open."""
    link = console.hyperlink(f"{terms.symbol}{cr.number}", cr.url)
    if cr.state is not ChangeRequestState.OPEN:
        suffix = "" if cr.state is ChangeRequestState.UNKNOWN else f" {cr.state.value}"
        return f"{link}{suffix}"
    parts = [link, "draft" if cr.draft else "open"]
    if cr.checks in CHECK_MARKS:
        parts.append(CHECK_MARKS[cr.checks])
    if cr.review is not ReviewDecision.NONE:
        parts.append(cr.review.value)
    return " ".join(parts)


def _worktree_id_or_path(
    project: Project,
    worktree_ids: Mapping[Worktree, tuple[str, ...]],
    wt: Worktree,
) -> str:
    """Return the first worktree ID of ``wt``, or its path in the project."""
    found = worktree_ids.get(wt, ())
    if found:
        return found[0]
    try:
        return wt.path.resolve().relative_to(project.root.resolve()).as_posix()
    except ValueError:
        return str(wt.path)
