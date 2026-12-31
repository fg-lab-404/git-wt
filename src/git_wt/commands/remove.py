# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt remove``: remove a worktree and its branch, or every merged one."""

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

import click
from click.shell_completion import CompletionItem

from git_wt import completion, console, providers, shell, worktree
from git_wt.change_requests import ChangeRequestCheckout, ProviderTerms
from git_wt.config import ProjectConfig, load_project_config
from git_wt.errors import GitWtError, raise_failures
from git_wt.external_clis import git
from git_wt.locking import locked_project
from git_wt.log import logger
from git_wt.project import Project, find_project
from git_wt.providers import ChangeRequestCommits, ChangeRequestState, RepoProvider
from git_wt.worktree import RemovalOptions, Worktree


@dataclass(frozen=True)
class _RemoveFlags:
    """Flags accepted by ``remove``.

    Attributes:
        merged: Remove every worktree whose branch has a merged PR/MR.
        merged_dry_run: With ``merged``, print the plan and exit.
        merged_yes: With ``merged``, skip the confirmation prompt.
        force: Remove even with local changes or unpushed commits.
        no_hooks: Skip the pre_remove hooks.

    """

    merged: bool = False
    merged_dry_run: bool = False
    merged_yes: bool = False
    force: bool = False
    no_hooks: bool = False


def _complete_name(
    ctx: click.Context,
    param: click.Parameter,
    incomplete: str,
) -> list[CompletionItem]:
    """Complete NAME with worktree IDs; --merged takes no NAME."""
    if ctx.params.get("merged"):
        return []
    return completion.complete_worktree_ids(ctx, param, incomplete)


# git-wt remove [<name>] [--force] [--no-hooks]
# git-wt remove --merged [--dry-run] [--yes] [--force] [--no-hooks]
#   Runs the pre_remove hooks, then removes the worktree and branch for <name>.
#   <name> resolves the same way as in `switch`, pull/merge requests included. It
#   names the worktree at worktrees/<branch>, or the task folder worktree that has
#   that branch checked out. Without <name>, it removes the worktree that holds
#   the working directory.
#   --merged removes every worktree whose branch has a merged PR/MR, and every
#   PR/MR worktree that landed (uses `gh` or `glab`).
#   --force removes even with local changes or unpushed commits.
@click.command("remove")
@click.argument("name", required=False, shell_complete=_complete_name)
@click.option(
    "--merged",
    is_flag=True,
    help="Remove every worktree whose PR/MR merged or landed.",
)
@click.option(
    "--dry-run",
    "merged_dry_run",
    is_flag=True,
    help="With --merged: print the plan and exit.",
)
@click.option(
    "--yes",
    "merged_yes",
    is_flag=True,
    help="With --merged: skip the confirmation prompt.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Remove even with local changes or unpushed commits.",
)
@click.option("--no-hooks", is_flag=True, help="Skip the pre_remove hooks.")
def cli(name: str | None, **flag_values: bool) -> None:
    """Remove the worktree for NAME, or merged ones.

    With --merged, remove every worktree whose branch has a merged PR/MR, and
    every pull/merge request's worktree that landed: merged, or closed by a
    commit. Without NAME, remove the worktree that holds the working directory.
    """
    flags = _RemoveFlags(**flag_values)
    if name is not None and flags.merged:
        msg = "pass <name> or --merged, not both"
        raise click.UsageError(msg)
    if not flags.merged and (flags.merged_dry_run or flags.merged_yes):
        msg = "--dry-run and --yes apply to --merged only"
        raise click.UsageError(msg)
    if flags.merged:
        _remove_merged(flags)
    else:
        _remove_single(name, flags)


def _remove_single(name: str | None, flags: _RemoveFlags) -> None:
    """Remove ``name``'s worktree, or the current one, under one hold of the lock."""
    with locked_project() as (project, config):
        if name is None:
            wt = _current_worktree(project)
        else:
            wt = worktree.worktree_by_id(project, config, name)
        removal = RemovalOptions.from_cli_flags(
            force=flags.force,
            no_hooks=flags.no_hooks,
        )
        shell.follow(_remove_one(project, config, wt, removal), "worktree")


def _current_worktree(project: Project) -> Worktree:
    """Return the innermost worktree that holds the working directory."""
    wt = worktree.at_cwd(project)
    if wt is None:
        msg = "not inside a worktree; pass <name> or --merged"
        raise click.UsageError(msg)
    return wt


def _remove_one(
    project: Project,
    config: ProjectConfig,
    wt: Worktree,
    removal: RemovalOptions,
) -> Path | None:
    """Remove ``wt`` and report what was deleted.

    Return where git-wt went when it was inside ``wt``, for ``shell.follow``.
    """
    removed = worktree.remove(project, config, wt, removal)
    removed.report_removed()
    return removed.moved_to


@dataclass(frozen=True)
class MergedWorktree:
    """A worktree whose branch tip is part of a merged change request."""

    wt: Worktree
    branch: str
    number: int
    tip: str
    terms: ProviderTerms


def _merged_worktrees(
    project: Project,
    config: ProjectConfig,
) -> tuple[ProviderTerms, list[MergedWorktree]]:
    """Ask the project's provider about every worktree's branch at once."""
    tips = git.branch_tips(project.main)
    cr_by_branch = worktree.change_request_checkouts(project)
    branches = [
        (wt, wt.branch, tips[wt.branch])
        for wt in worktree.list_worktrees(project)
        if wt.branch is not None and wt.branch in tips
    ]
    own = [branch for _, branch, _ in branches if branch not in cr_by_branch]
    recorded = [
        cr_by_branch[branch] for _, branch, _ in branches if branch in cr_by_branch
    ]
    candidates = providers.resolve_required_providers(project, config)

    # Fetch recent merged PRs/MRs for own branches (`merged`) and commit/state
    # records for checkouts (`landed`, checked for merged or closed-by-commit).
    def query_merged_and_landed_requests(
        provider: RepoProvider,
    ) -> tuple[dict[str, list[ChangeRequestCommits]], dict[str, ChangeRequestCommits]]:
        if not own and not recorded:
            return {}, {}
        # Single-kind fast paths: skip resolving repository separately.
        if not recorded:
            return provider.merged_change_requests(project.main, own), {}
        if not own:
            return {}, provider.change_requests_for_checkouts(project.main, recorded)
        # Mixed worktrees: resolve repo once and query both kinds in parallel.
        repo = provider.repository(project.main)
        with ThreadPoolExecutor(max_workers=1) as pool:
            merged = pool.submit(
                provider.merged_change_requests,
                project.main,
                own,
                repository=repo,
            )
            landed = provider.change_requests_for_checkouts(
                project.main,
                recorded,
                repository=repo,
            )
        return merged.result(), landed

    provider, (found, landed) = providers.run_provider_with_fallback(
        candidates,
        query_merged_and_landed_requests,
    )
    terms = provider.terms
    merged_worktrees: list[MergedWorktree] = []
    for wt, branch, tip in branches:
        checkout = cr_by_branch.get(branch)
        if checkout is None:
            merged_wt = _merged_branch_worktree(
                wt,
                branch,
                tip,
                found.get(branch, []),
                terms,
            )
        else:
            cr = landed.get(branch)
            merged_wt = _landed_change_request_worktree(project, wt, tip, checkout, cr)
        if merged_wt is not None:
            merged_worktrees.append(merged_wt)
    return terms, merged_worktrees


def _merged_branch_worktree(
    wt: Worktree,
    branch: str,
    tip: str,
    crs: Sequence[ChangeRequestCommits],
    terms: ProviderTerms,
) -> MergedWorktree | None:
    """Return ``wt`` when one of its branch's merged ``crs`` contains ``tip``."""
    found = providers.find_change_request_containing_commit(crs, tip)
    if found is not None:
        logger.info(
            "branch %s is in merged %s %s%d",
            branch,
            terms.noun,
            terms.symbol,
            found.number,
        )
        return MergedWorktree(wt, branch, found.number, tip, terms)
    if crs:
        _note_missing_tip(
            branch,
            f"merged {terms.noun} {terms.symbol}{crs[0].number}",
        )
    return None


# Landed means merged or closed by commit; untouched checkouts stay removable.
def _landed_change_request_worktree(
    project: Project,
    wt: Worktree,
    tip: str,
    checkout: ChangeRequestCheckout,
    cr: ChangeRequestCommits | None,
) -> MergedWorktree | None:
    """Return ``wt`` when change request ``cr`` landed and holds the branch's work."""
    # No provider record (different repository or not found): skip silently.
    if cr is None:
        return None
    branch, number, terms = checkout.branch, checkout.number, checkout.terms
    # Not landed: note closed PRs/MRs with a manual remove hint; skip open ones.
    if not cr.landed:
        if cr.state is ChangeRequestState.CLOSED:
            remove = f"git-wt remove {checkout.worktree_id}"
            console.note(
                f"{branch}: {terms.noun} {terms.symbol}{number} was closed without "
                f"landing; skipped (remove it with: {remove})",
            )
        return None
    # Landed (merged, or closed by a commit on GitHub): removable if tip is in
    # the landed commits or no unpushed commits sit past the original checkout.
    if tip in cr.commits or worktree.change_request_branch_untouched(
        project,
        checkout,
        tip,
    ):
        logger.info(
            "branch %s holds %s %s%d, which landed",
            branch,
            terms.noun,
            terms.symbol,
            number,
        )
        return MergedWorktree(wt, branch, number, tip, terms)
    # Landed, but local commits sit past checkout: keep the worktree and note why.
    ended = "merged" if cr.state is ChangeRequestState.MERGED else "landed"
    _note_missing_tip(branch, f"{ended} {terms.noun} {terms.symbol}{number}")
    return None


def _note_missing_tip(branch: str, cr_description: str) -> None:
    """Note that ``branch`` is skipped: its ``cr_description`` ends before the tip."""
    console.note(
        f"{branch}: {cr_description} does not contain "
        "the branch's latest commit; skipped",
    )


def _remove_all(
    project: Project,
    config: ProjectConfig,
    merged_worktrees: list[MergedWorktree],
    flags: _RemoveFlags,
) -> list[str]:
    """Remove each merged worktree still as listed; return the failed branches."""
    worktrees = worktree.list_worktrees(project)
    tips = git.branch_tips(project.main)
    failed: list[str] = []
    # The options every merged worktree shares: branch_merged skips the
    # unpushed-branch check, since --merged removes only worktrees whose change
    # request landed.
    merged_removal_options = replace(
        RemovalOptions.from_cli_flags(force=flags.force, no_hooks=flags.no_hooks),
        branch_merged=True,
    )
    for merged_wt in merged_worktrees:
        wt = merged_wt.wt
        if worktree.worktree_at_path(project, wt.path, worktrees) != wt:
            console.fail(f"{merged_wt.branch}: the worktree changed since listing")
            failed.append(merged_wt.branch)
            continue
        if tips.get(merged_wt.branch) != merged_wt.tip:
            console.fail(
                f"{merged_wt.branch}: moved past its merged {merged_wt.terms.noun}",
            )
            failed.append(merged_wt.branch)
            continue
        removal = replace(merged_removal_options, branch=merged_wt.branch)
        try:
            shell.follow(_remove_one(project, config, wt, removal), "worktree")
        except GitWtError as exc:
            console.fail(f"{merged_wt.branch}: {exc}")
            failed.append(merged_wt.branch)
    return failed


def _remove_merged(flags: _RemoveFlags) -> None:
    """List, confirm, then remove; the project lock is held only for the removal."""
    project = find_project()
    config = load_project_config(project)
    terms, merged_worktrees = _merged_worktrees(project, config)
    if not merged_worktrees:
        logger.info("no worktrees with a merged %s", terms.noun)
        console.echo(f"No worktrees with a merged {terms.noun}.")
        return
    console.echo(f"Worktrees with a merged {terms.noun} ({len(merged_worktrees)}):")
    for merged_wt in merged_worktrees:
        path = console.tilde_path(merged_wt.wt.path)
        sym = merged_wt.terms.symbol
        console.echo(f"  {merged_wt.branch}  ({sym}{merged_wt.number})  {path}")
    if flags.merged_dry_run:
        return
    if not flags.merged_yes and not console.confirm(
        "Remove these worktrees and branches?",
    ):
        return
    with locked_project(warn_unknown=False) as (locked, locked_config):
        failed = _remove_all(locked, locked_config, merged_worktrees, flags)
    raise_failures(failed, len(merged_worktrees), "removal")
