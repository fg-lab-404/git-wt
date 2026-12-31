# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""GitLab repository provider backed by the ``glab`` CLI."""

import os
import signal
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import override
from urllib.parse import urlsplit

from git_wt import console, proc
from git_wt.change_requests import (
    GITLAB,
    GITLAB_TERMS,
    ChangeRequestCheckout,
    ChangeRequestHead,
    ChangeRequestNumber,
    ChangeRequestRef,
    ChangeRequestUrl,
    fork_owner_matches,
)
from git_wt.errors import GitError, GitWtError, UnsupportedRemoteError
from git_wt.external_clis import git
from git_wt.log import logger
from git_wt.proc import ProcessResult
from git_wt.providers.base import (
    ChangeRequestCommits,
    ChangeRequestState,
    ChangeRequestStatus,
    ChangeRequestView,
    ChecksState,
    GraphQLBatchConfig,
    GraphQLTarget,
    LookupResult,
    RemoteRepository,
    RepoProvider,
    ReviewDecision,
    env_without_submodule_recursion,
    extract_graphql_connection_nodes,
    get_nested_json_string,
    get_nested_json_value,
    graphql_error_message,
    match_provider_results_to_checkouts,
    parse_graphql_batch_result,
    raise_unexpected_cli_output,
    try_parse_json,
)

GLAB_MISSING = "glab is not installed (https://gitlab.com/gitlab-org/cli)"
NOT_ON_GITLAB = "point to a known GitLab host"
AUTH_MISSING_MARKER = "No token provided"
UNAUTHORIZED_MARKERS = ("401 Unauthorized", "HTTP 401")
GLAB_NON_INTERACTIVE_ENV: Mapping[str, str] = {
    "GLAB_CHECK_UPDATE": "false",
    "GLAB_NO_PROMPT": "true",
}
GLAB_ENV_VARS = (
    "GITLAB_HOST",
    "GL_HOST",
    "GITLAB_URI",
    "GITLAB_REPO",
    "GLAB_REMOTE_ALIAS",
)
GRAPHQL_BATCH = GraphQLBatchConfig(
    command="glab api graphql",
    root_field="project",
    ignore_not_found=False,
)

STATE_BY_NAME: Mapping[str, ChangeRequestState] = {
    "opened": ChangeRequestState.OPEN,
    "locked": ChangeRequestState.OPEN,
    "merged": ChangeRequestState.MERGED,
    "closed": ChangeRequestState.CLOSED,
}
CHECKS_BY_PIPELINE_STATUS: Mapping[str, ChecksState] = {
    "SUCCESS": ChecksState.PASSING,
    "RUNNING": ChecksState.PENDING,
    "PENDING": ChecksState.PENDING,
    "CREATED": ChecksState.PENDING,
    "WAITING_FOR_RESOURCE": ChecksState.PENDING,
    "PREPARING": ChecksState.PENDING,
    "WAITING_FOR_CALLBACK": ChecksState.PENDING,
    "SCHEDULED": ChecksState.PENDING,
    "MANUAL": ChecksState.PENDING,
    "FAILED": ChecksState.FAILING,
    "CANCELED": ChecksState.FAILING,
    "CANCELING": ChecksState.FAILING,
    "SKIPPED": ChecksState.NONE,
}

QUERY_MRS_BY_SOURCE_BRANCH = (
    "{alias}: mergeRequests(sourceBranches: [${alias}], {pick}) {{ nodes {{ ...mr }} }}"
)
QUERY_MR_BY_IID = "{alias}: mergeRequest(iid: ${alias}) {{ ...mr }}"
QUERY_ORDER_NEWEST_FIRST = "sort: CREATED_DESC"
QUERY_MR_STATUS_FIELDS = (
    "fragment mr on MergeRequest { iid webUrl state draft approved"
    " detailedMergeStatus"
    " headPipeline { status }"
    " reviewers { nodes { mergeRequestInteraction { reviewState } } } }"
)
QUERY_MR_VIEW_FIELDS = (
    "fragment mr on MergeRequest { iid webUrl sourceBranch"
    " author { username }"
    " sourceProject { fullPath }"
    " targetProject { fullPath } }"
)
QUERY_MR_VIEW_BY_IID = (
    "query($fullPath: ID!, $iid: String!) "
    "{ project(fullPath: $fullPath) { id mergeRequest(iid: $iid) { ...mr } } } "
    f"{QUERY_MR_VIEW_FIELDS}"
)
QUERY_MR_VIEW_BY_BRANCH = (
    "query($fullPath: ID!, $branch: String!) "
    "{ project(fullPath: $fullPath) { id "
    "mergeRequests(sourceBranches: [$branch], sort: CREATED_DESC, first: 20) "
    "{ nodes { ...mr } } } } "
    f"{QUERY_MR_VIEW_FIELDS}"
)
QUERY_MR_COMMITS_BY_BRANCH_FIELDS = (
    "fragment mr on MergeRequest { iid diffHeadSha"
    " commits(last: 100) { nodes { sha } } }"
)
QUERY_MR_COMMITS_BY_IID_FIELDS = (
    "fragment mr on MergeRequest { iid webUrl state diffHeadSha"
    " commits(last: 100) { nodes { sha } } }"
)


def _glab_non_interactive_env(
    *,
    disable_submodule_recursion: bool = False,
) -> dict[str, str]:
    """Return environment for ``glab`` with update checks and prompts disabled."""
    if disable_submodule_recursion:
        return env_without_submodule_recursion(GLAB_NON_INTERACTIVE_ENV)
    return {**os.environ, **GLAB_NON_INTERACTIVE_ENV}


def _glab_run(
    cwd: Path,
    *args: str,
    timeout: float | None = None,
    check: bool = True,
) -> ProcessResult:
    """Run ``glab <args>`` in ``cwd``; raise on failure or timeout."""
    glab = proc.executable("glab", GLAB_MISSING)
    result = proc.run(
        [glab, *args],
        cwd=cwd,
        env=_glab_non_interactive_env(),
        timeout=timeout,
    )
    if check and result.returncode != 0:
        raise _build_glab_error(args, result)
    return result


def _extract_glab_error_line(stderr: str) -> str:
    """Return the first meaningful stderr line from ``glab``, stripped of prefixes."""
    for raw in stderr.splitlines():
        line = raw.strip()
        if not line:
            continue
        for prefix in ("glab: ", "ERROR: ", "error: "):
            if line.startswith(prefix):
                return line.removeprefix(prefix)
        return line
    return ""


def _build_glab_error(args: Sequence[str], result: ProcessResult) -> GitWtError:
    """Return the error for the failed ``glab <args>``; the log gets the whole failure.

    Missing or rejected tokens give the ``glab auth login`` hint; repositories
    with no remote on a known GitLab host give ``UnsupportedRemoteError``.
    """
    failure = proc.failure(f"glab {' '.join(args[:2])}", result)
    logger.warning("%s", failure)
    # Off-GitLab host: return UnsupportedRemoteError so provider fallback can advance.
    if NOT_ON_GITLAB in result.stderr:
        reason = _extract_glab_error_line(result.stderr) or failure
        return UnsupportedRemoteError(reason)
    # Missing or rejected token: point directly to `glab auth login`.
    if AUTH_MISSING_MARKER in result.stderr:
        msg = "glab is not authenticated; run: glab auth login"
    elif any(marker in result.stderr for marker in UNAUTHORIZED_MARKERS):
        msg = "GitLab rejected glab's token; run: glab auth login"
    else:
        # Prefer first stderr line; fall back to GraphQL JSON errors on stdout.
        reason = _extract_glab_error_line(result.stderr)
        if not reason:
            graphql_msg = graphql_error_message(try_parse_json(result.stdout))
            if graphql_msg is not None:
                logger.warning("glab GraphQL error: %s", graphql_msg)
                return GitWtError(graphql_msg)
        msg = reason or failure
    return GitWtError(msg)


def _normalize_project_id(raw: object) -> str | None:
    """Normalize a GitLab REST numeric ID or GraphQL GID to its numeric string.

    Examples:
        12345                       -> "12345"
        "gid://gitlab/Project/123"  -> "123"
        "123"                       -> "123"
        None                        -> None

    """
    if isinstance(raw, int) and not isinstance(raw, bool):
        return str(raw)
    if isinstance(raw, str) and raw:
        tail = raw.rsplit("/", 1)[-1]
        return tail if tail.isdigit() else raw
    return None


def _parse_merge_request_iid(value: object) -> int | None:
    """Parse a GitLab merge request IID (GraphQL string or JSON int) as an int."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit():
        return int(value)
    return None


def _parse_gitlab_repository(
    command: str,
    node: object,
    raw_output: str,
) -> RemoteRepository:
    """Return the ``RemoteRepository`` from ``glab repo view --output json``."""
    url = get_nested_json_string(node, "web_url")
    host = urlsplit(url).netloc
    path = get_nested_json_string(node, "path_with_namespace")
    if not (host and path and "/" in path):
        raise_unexpected_cli_output(command, raw_output)
    repo_id = _normalize_project_id(get_nested_json_value(node, "id"))
    return RemoteRepository(host, path, url, repo_id=repo_id)


def _parse_merge_request_review_decision(node: object) -> ReviewDecision:
    """Derive a normalized ``ReviewDecision`` from a GitLab ``MergeRequest`` node."""
    detailed = get_nested_json_string(node, "detailedMergeStatus").upper()
    reviewers = get_nested_json_value(node, "reviewers", "nodes")
    # Changes requested takes precedence (via merge status or any reviewer).
    if detailed == "REQUESTED_CHANGES":
        return ReviewDecision.CHANGES_REQUESTED
    if isinstance(reviewers, list):
        for reviewer in reviewers:
            state = get_nested_json_string(
                reviewer,
                "mergeRequestInteraction",
                "reviewState",
            ).upper()
            if state == "REQUESTED_CHANGES":
                return ReviewDecision.CHANGES_REQUESTED
    # Approved overrides pending-review status when no changes are requested.
    if get_nested_json_value(node, "approved") is True:
        return ReviewDecision.APPROVED
    if detailed == "NOT_APPROVED":
        return ReviewDecision.REVIEW_REQUIRED
    return ReviewDecision.NONE


def _parse_merge_request_commits(
    node: object,
    *,
    default_state: ChangeRequestState = ChangeRequestState.UNKNOWN,
) -> ChangeRequestCommits | None:
    """Return the ``ChangeRequestCommits`` one GitLab ``mr`` node describes."""
    number = _parse_merge_request_iid(get_nested_json_value(node, "iid"))
    if number is None:
        return None
    oids: set[object] = {get_nested_json_value(node, "diffHeadSha")}
    commits = get_nested_json_value(node, "commits", "nodes")
    if isinstance(commits, list):
        oids.update(get_nested_json_value(commit, "sha") for commit in commits)
    raw_state = get_nested_json_string(node, "state").lower()
    state = STATE_BY_NAME.get(raw_state, default_state)
    return ChangeRequestCommits(
        number,
        frozenset(oid for oid in oids if isinstance(oid, str) and oid),
        state=state,
        url=get_nested_json_string(node, "webUrl"),
        landed=state is ChangeRequestState.MERGED,
    )


def _parse_merge_request_status(node: object) -> ChangeRequestStatus | None:
    """Return the normalized status one GitLab ``mr`` GraphQL node describes."""
    number = _parse_merge_request_iid(get_nested_json_value(node, "iid"))
    if number is None:
        return None
    raw_state = get_nested_json_string(node, "state").lower()
    pipeline_status = get_nested_json_string(node, "headPipeline", "status").upper()
    return ChangeRequestStatus(
        number=number,
        url=get_nested_json_string(node, "webUrl"),
        state=STATE_BY_NAME.get(raw_state, ChangeRequestState.UNKNOWN),
        draft=get_nested_json_value(node, "draft") is True,
        review=_parse_merge_request_review_decision(node),
        checks=CHECKS_BY_PIPELINE_STATUS.get(pipeline_status, ChecksState.NONE),
    )


def _parse_merge_request_view(
    node: object,
    target_repo: RemoteRepository,
    repo_id: str | None,
    raw_output: str,
) -> ChangeRequestView:
    """Convert one GitLab GraphQL ``mr`` node into a ``ChangeRequestView``."""
    number = _parse_merge_request_iid(get_nested_json_value(node, "iid"))
    url = get_nested_json_string(node, "webUrl")
    head_ref = get_nested_json_string(node, "sourceBranch")
    if number is None or not url or not head_ref:
        raise_unexpected_cli_output("glab api graphql", raw_output)
    source_path = get_nested_json_string(node, "sourceProject", "fullPath")
    target_path = (
        get_nested_json_string(node, "targetProject", "fullPath") or target_repo.path
    )
    from_fork = source_path.casefold() != target_path.casefold()
    return ChangeRequestView(
        number=number,
        url=url,
        author=get_nested_json_string(node, "author", "username"),
        head_ref=head_ref,
        head_owner=source_path,
        from_fork=from_fork,
        repo_id=repo_id,
    )


def _snapshot_tracked_worktree_edits(worktree: Path) -> tuple[str | None, str | None]:
    """Return ``(head_before, saved_edits)`` before a forced reset.

    Warns visibly if snapshotting fails (for example on an unmerged index) so
    ``--force`` can still proceed without silently hiding the gap.
    """
    head_before, _ = git.head(worktree)
    try:
        saved_edits = git.stash_create(worktree)
    except GitError as exc:
        logger.warning("could not snapshot local changes in %s: %s", worktree, exc)
        console.warn(f"could not snapshot local changes before reset: {exc}")
        return head_before, None
    return head_before, saved_edits


def _restore_tracked_worktree_edits(
    worktree: Path,
    head_before: str | None,
    saved_edits: str | None,
) -> None:
    """Restore snapshotted tracked edits if ``worktree`` stayed at ``head_before``.

    Clears partial tracked/index edits before applying ``saved_edits``. When
    ``HEAD`` already moved or re-applying fails, warns with the exact recovery
    command containing ``saved_edits`` so changes remain recoverable.
    """
    if saved_edits is None or head_before is None:
        return
    recover = f"git -C {console.shell_path(worktree)} stash apply --index {saved_edits}"
    # Defer termination signals so reset and stash apply complete atomically.
    mask = signal.pthread_sigmask(signal.SIG_BLOCK, proc.DEFERRED_SIGNALS)
    try:
        # HEAD already moved: keep the new commit and print the recovery command.
        current_head, _ = git.head(worktree)
        if current_head != head_before:
            console.warn(
                f"HEAD moved during failed checkout; recover prior local changes "
                f"with: {recover}",
            )
            return
        # Clear any partial tracked writes from glab before reapplying the snapshot.
        git.reset_hard(worktree)
        git.stash_apply(worktree, saved_edits)
    except GitError as exc:
        console.warn(
            f"could not restore local changes in {worktree}: {exc} "
            f"(recover with: {recover})",
        )
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, mask)


class GitLabProvider(RepoProvider):
    """GitLab provider wrapping the ``glab`` CLI and GitLab's GraphQL API."""

    name = GITLAB
    display_name = "GitLab"
    cli_name = "glab"
    terms = GITLAB_TERMS
    set_default_repo_hint = "glab config set remote_alias <remote>"
    supports_repository_redirect = False

    @override
    def matches_repo_config(self, config_pairs: Mapping[str, str]) -> bool:
        """Return whether git config holds a ``glab-resolved`` or ``glab.*`` marker."""
        return any(
            value
            and (
                (key.startswith("remote.") and key.endswith(".glab-resolved"))
                or key.startswith("glab.")
            )
            for key, value in config_pairs.items()
        )

    @override
    def matches_env(self) -> bool:
        """Return whether GitLab CLI host/repo env vars are set."""
        return any(os.environ.get(var) for var in GLAB_ENV_VARS)

    @override
    def change_request_url(self, repo: RemoteRepository, number: int) -> str:
        """Return ``<repo.url>/-/merge_requests/<number>``."""
        return f"{repo.url.rstrip('/')}/-/merge_requests/{number}"

    @override
    def view_change_request(
        self,
        cwd: Path,
        ref: ChangeRequestRef,
    ) -> ChangeRequestView:
        """Return metadata for the merge request ``ref`` names via GitLab GraphQL."""
        repo = self.repository(cwd)
        match ref:
            case ChangeRequestNumber(number=number) | ChangeRequestUrl(number=number):
                return self._fetch_merge_request_by_iid(cwd, repo, number)
            case ChangeRequestHead(owner=owner, branch=branch):
                return self._fetch_merge_request_by_source_branch(
                    cwd,
                    repo,
                    owner,
                    branch,
                )

    # GitLab's `iid` (internal ID) is the project-scoped `!N` MR number.
    def _fetch_merge_request_by_iid(
        self,
        cwd: Path,
        repo: RemoteRepository,
        iid: int,
    ) -> ChangeRequestView:
        args = [
            "api",
            "graphql",
            "--hostname",
            repo.host,
            "-f",
            f"fullPath={repo.path}",
            "-f",
            f"iid={iid}",
            "-f",
            f"query={QUERY_MR_VIEW_BY_IID}",
        ]
        project_data, raw = self._run_single_project_graphql_query(cwd, args)
        node = get_nested_json_value(project_data, "mergeRequest")
        if node is None:
            msg = f"no merge request !{iid} found in {repo.path}"
            raise GitWtError(msg)
        repo_id = (
            _normalize_project_id(get_nested_json_value(project_data, "id"))
            or repo.repo_id
        )
        return _parse_merge_request_view(node, repo, repo_id, raw)

    def _fetch_merge_request_by_source_branch(
        self,
        cwd: Path,
        repo: RemoteRepository,
        owner: str,
        branch: str,
    ) -> ChangeRequestView:
        args = [
            "api",
            "graphql",
            "--hostname",
            repo.host,
            "-f",
            f"fullPath={repo.path}",
            "-f",
            f"branch={branch}",
            "-f",
            f"query={QUERY_MR_VIEW_BY_BRANCH}",
        ]
        project_data, raw = self._run_single_project_graphql_query(cwd, args)
        nodes = get_nested_json_value(project_data, "mergeRequests", "nodes")
        if not isinstance(nodes, list):
            raise_unexpected_cli_output("glab api graphql", raw)
        repo_id = (
            _normalize_project_id(get_nested_json_value(project_data, "id"))
            or repo.repo_id
        )
        for node in nodes:
            source_path = get_nested_json_string(node, "sourceProject", "fullPath")
            target_path = (
                get_nested_json_string(node, "targetProject", "fullPath") or repo.path
            )
            # Forks accept top-level namespace shorthand; same-repo MRs match full path.
            from_fork = source_path.casefold() != target_path.casefold()
            if fork_owner_matches(source_path, owner, allow_namespace=from_fork):
                return _parse_merge_request_view(node, repo, repo_id, raw)
        msg = f"no merge request found for {owner}:{branch}"
        raise GitWtError(msg)

    def _run_single_project_graphql_query(
        self,
        cwd: Path,
        args: Sequence[str],
    ) -> tuple[object, str]:
        output = _glab_run(cwd, *args).stdout
        response = try_parse_json(output)
        error_msg = graphql_error_message(response)
        if error_msg is not None:
            raise GitWtError(error_msg)
        project_data = get_nested_json_value(response, "data", "project")
        if not isinstance(project_data, dict):
            raise_unexpected_cli_output("glab api graphql", output)
        return project_data, output

    @override
    def checkout_change_request(
        self,
        worktree: Path,
        number: int,
        branch: str,
        *,
        force: bool = False,
    ) -> None:
        """Check out merge request ``number`` on ``branch`` in ``worktree``.

        With ``force``, tracked local edits are snapshotted before resetting so
        ``glab mr checkout --force`` can run cleanly, and restored if the
        checkout fails or is interrupted before moving ``HEAD``. Submodule
        recursion is disabled for git commands ``glab`` spawns.
        """
        glab = proc.executable("glab", GLAB_MISSING)
        head_before: str | None = None
        saved_edits: str | None = None
        # Snapshot tracked edits before resetting for `glab mr checkout --force`.
        if force:
            head_before, saved_edits = _snapshot_tracked_worktree_edits(worktree)
        argv = [glab, "mr", "checkout", str(number), "--branch", branch]
        if force:
            argv.append("--force")
        env = _glab_non_interactive_env(disable_submodule_recursion=True)
        try:
            # Mask signals across reset_hard so an interrupt lands in the handler below.
            if force:
                mask = signal.pthread_sigmask(signal.SIG_BLOCK, proc.DEFERRED_SIGNALS)
                try:
                    git.reset_hard(worktree)
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            returncode = proc.stream(argv, cwd=worktree, env=env, detach=True)
        except BaseException:
            # Restore snapshotted edits on interruption or unexpected error.
            _restore_tracked_worktree_edits(worktree, head_before, saved_edits)
            raise
        if returncode != 0:
            # Restore snapshotted edits when glab exits non-zero.
            _restore_tracked_worktree_edits(worktree, head_before, saved_edits)
            msg = f"glab mr checkout failed (exit {returncode})"
            raise GitWtError(msg)

    @override
    def merged_change_requests(
        self,
        cwd: Path,
        branches: Sequence[str],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> dict[str, list[ChangeRequestCommits]]:
        """Return the 30 newest merged merge requests of each branch, newest first."""
        pick = f"state: merged, first: 30, {QUERY_ORDER_NEWEST_FIRST}"
        found = self._query_merge_requests_by_branch(
            GraphQLTarget(cwd, timeout=timeout, repository=repository),
            branches,
            pick,
            QUERY_MR_COMMITS_BY_BRANCH_FIELDS,
        )
        if found.unknown:
            raise GitWtError(found.problem or "glab could not look up every branch")
        return {
            branch: [
                mr
                for node in nodes
                if (
                    mr := _parse_merge_request_commits(
                        node,
                        default_state=ChangeRequestState.MERGED,
                    )
                )
                is not None
            ]
            for branch, nodes in found.found.items()
        }

    def merge_requests_by_iid(
        self,
        cwd: Path,
        mr_iids: Sequence[int],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> dict[int, ChangeRequestCommits]:
        """Return each numbered merge request with its state, URL, and commits."""
        found = self._query_merge_requests_by_iid(
            GraphQLTarget(cwd, timeout=timeout, repository=repository),
            mr_iids,
            QUERY_MR_COMMITS_BY_IID_FIELDS,
        )
        if found.unknown:
            raise GitWtError(
                found.problem or "glab could not look up every merge request",
            )
        return {
            iid: mr
            for iid, node in found.found.items()
            if (mr := _parse_merge_request_commits(node)) is not None
        }

    @override
    def change_requests_for_checkouts(
        self,
        cwd: Path,
        checkouts: Sequence[ChangeRequestCheckout],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> dict[str, ChangeRequestCommits]:
        """Return what GitLab says about the merge request each checkout holds."""
        iids = sorted({checkout.number for checkout in checkouts})
        found = self.merge_requests_by_iid(
            cwd,
            iids,
            timeout=timeout,
            repository=repository,
        )
        return match_provider_results_to_checkouts(checkouts, found, self.parse_url)

    def merge_request_statuses(
        self,
        cwd: Path,
        mr_iids: Sequence[int],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> LookupResult[int, ChangeRequestStatus]:
        """Return where each numbered merge request stands."""
        found = self._query_merge_requests_by_iid(
            GraphQLTarget(cwd, timeout=timeout, repository=repository),
            mr_iids,
            QUERY_MR_STATUS_FIELDS,
        )
        statuses = {
            iid: mr
            for iid, node in found.found.items()
            if (mr := _parse_merge_request_status(node)) is not None
        }
        return LookupResult(statuses, found.unknown, found.problem)

    @override
    def change_request_statuses_for_checkouts(
        self,
        cwd: Path,
        checkouts: Sequence[ChangeRequestCheckout],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> LookupResult[str, ChangeRequestStatus]:
        """Return where the merge request each checkout holds stands, by branch."""
        iids = sorted({checkout.number for checkout in checkouts})
        result = self.merge_request_statuses(
            cwd,
            iids,
            timeout=timeout,
            repository=repository,
        )
        found = match_provider_results_to_checkouts(
            checkouts,
            result.found,
            self.parse_url,
        )
        unknown = frozenset(
            checkout.branch for checkout in checkouts if checkout.branch not in found
        )
        return LookupResult(found, unknown, result.problem)

    @override
    def change_request_statuses_for_branches(
        self,
        cwd: Path,
        branches: Sequence[str],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> LookupResult[str, ChangeRequestStatus]:
        """Return the newest merge request, in any state, of each branch."""
        pick = f"first: 1, {QUERY_ORDER_NEWEST_FIRST}"
        found = self._query_merge_requests_by_branch(
            GraphQLTarget(cwd, timeout=timeout, repository=repository),
            branches,
            pick,
            QUERY_MR_STATUS_FIELDS,
        )
        statuses = {
            branch: mr
            for branch, nodes in found.found.items()
            if nodes and (mr := _parse_merge_request_status(nodes[0])) is not None
        }
        return LookupResult(statuses, found.unknown, found.problem)

    @override
    def repository(
        self,
        cwd: Path,
        *,
        timeout: float | None = None,
    ) -> RemoteRepository:
        """Return the host, full path, URL, and ID of the repo ``glab`` picks."""
        output = _glab_run(
            cwd,
            "repo",
            "view",
            "--output",
            "json",
            timeout=timeout,
        ).stdout
        return _parse_gitlab_repository(
            "glab repo view",
            try_parse_json(output),
            output,
        )

    @override
    def resolve_repository_redirect(
        self,
        cwd: Path,
        host: str,
        repo_path: str,
        *,
        timeout: float | None = None,
    ) -> RemoteRepository | None:
        """Return ``None``; GitLab project renames match via stored ``project_id``."""
        del cwd, host, repo_path, timeout
        return None

    def _query_merge_requests_by_iid(
        self,
        target: GraphQLTarget,
        mr_iids: Sequence[int],
        fields: str,
    ) -> LookupResult[int, object]:
        return self._run_batched_project_graphql_query(
            target,
            {f"n{index}": iid for index, iid in enumerate(mr_iids)},
            lambda alias: QUERY_MR_BY_IID.format(alias=alias),
            fields,
        )

    def _query_merge_requests_by_branch(
        self,
        target: GraphQLTarget,
        branches: Sequence[str],
        pick: str,
        fields: str,
    ) -> LookupResult[str, list[object]]:
        answer = self._run_batched_project_graphql_query(
            target,
            {f"b{index}": branch for index, branch in enumerate(branches)},
            lambda alias: QUERY_MRS_BY_SOURCE_BRANCH.format(alias=alias, pick=pick),
            fields,
        )
        return extract_graphql_connection_nodes(answer)

    def _run_batched_project_graphql_query[K: (str, int)](
        self,
        target: GraphQLTarget,
        keys: Mapping[str, K],
        selection: Callable[[str], str],
        fields: str,
    ) -> LookupResult[K, object]:
        """Run one batched GraphQL query on ``target.repository`` (or ``glab``'s)."""
        if not keys:
            return LookupResult({})
        # Share one deadline across repo view and the GraphQL query.
        deadline = None if target.timeout is None else time.monotonic() + target.timeout
        repo = (
            self.repository(target.cwd, timeout=target.timeout)
            if target.repository is None
            else target.repository
        )
        params = ", ".join(f"${alias}: String!" for alias in keys)
        selections = " ".join(selection(alias) for alias in keys)
        query = (
            f"query($fullPath: ID!, {params}) "
            f"{{ project(fullPath: $fullPath) {{ {selections} }} }} {fields}"
        )
        args = ["api", "graphql", "--hostname", repo.host]
        args += ["-f", f"fullPath={repo.path}", "-f", f"query={query}"]
        for alias, key in keys.items():
            args += ["-f", f"{alias}={key}"]
        left = None if deadline is None else max(deadline - time.monotonic(), 0)
        result = _glab_run(target.cwd, *args, timeout=left, check=False)
        return parse_graphql_batch_result(
            GRAPHQL_BATCH,
            result,
            keys,
            lambda failed: _build_glab_error(args, failed),
        )
