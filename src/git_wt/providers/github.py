# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""GitHub repository provider backed by the ``gh`` CLI."""

import os
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import override
from urllib.parse import urlsplit

from git_wt import proc
from git_wt.change_requests import (
    GITHUB,
    GITHUB_TERMS,
    ChangeRequestCheckout,
    ChangeRequestHead,
    ChangeRequestNumber,
    ChangeRequestRef,
    ChangeRequestUrl,
)
from git_wt.errors import GitWtError, UnsupportedRemoteError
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
    match_provider_results_to_checkouts,
    parse_graphql_batch_result,
    raise_unexpected_cli_output,
    try_parse_json,
)

AUTH_REQUIRED = 4
UNAUTHORIZED = "HTTP 401"
NOT_ON_GITHUB = "point to a known GitHub host"
GH_MISSING = "gh is not installed (https://cli.github.com)"
GRAPHQL_BATCH = GraphQLBatchConfig(
    command="gh api graphql",
    root_field="repository",
    ignore_not_found=True,
)

STATE_BY_NAME: Mapping[str, ChangeRequestState] = {
    "OPEN": ChangeRequestState.OPEN,
    "MERGED": ChangeRequestState.MERGED,
    "CLOSED": ChangeRequestState.CLOSED,
}
REVIEW_BY_DECISION: Mapping[str, ReviewDecision] = {
    "APPROVED": ReviewDecision.APPROVED,
    "CHANGES_REQUESTED": ReviewDecision.CHANGES_REQUESTED,
    "REVIEW_REQUIRED": ReviewDecision.REVIEW_REQUIRED,
}
CHECKS_BY_STATE: Mapping[str, ChecksState] = {
    "SUCCESS": ChecksState.PASSING,
    "PENDING": ChecksState.PENDING,
    "EXPECTED": ChecksState.PENDING,
    "FAILURE": ChecksState.FAILING,
    "ERROR": ChecksState.FAILING,
}
QUERY_PRS_BY_HEAD_BRANCH = (
    "{alias}: pullRequests(headRefName: ${alias}, {pick}) {{ nodes {{ ...pr }} }}"
)
QUERY_PR_BY_NUMBER = "{alias}: pullRequest(number: ${alias}) {{ ...pr }}"
QUERY_ORDER_NEWEST_FIRST = "orderBy: {field: CREATED_AT, direction: DESC}"
QUERY_PR_STATUS_FIELDS = (
    "fragment pr on PullRequest { number url state isDraft reviewDecision"
    " commits(last: 1) { nodes { commit { statusCheckRollup { state } } } } }"
)
QUERY_PR_VIEW_JSON_FIELDS = (
    "number,url,author,headRefName,headRepositoryOwner,isCrossRepository"
)
QUERY_REPO_REDIRECT = (
    "query($owner: String!, $name: String!) "
    "{ repository(owner: $owner, name: $name) { nameWithOwner url } }"
)


def _gh_run(
    cwd: Path,
    *args: str,
    timeout: float | None = None,
    check: bool = True,
) -> ProcessResult:
    """Run ``gh <args>`` in ``cwd``; raise on failure or timeout.

    Without ``check``, a failure returns its result.
    """
    gh = proc.executable("gh", GH_MISSING)
    result = proc.run([gh, *args], cwd=cwd, timeout=timeout)
    if check and result.returncode != 0:
        raise _build_gh_error(args, result)
    return result


def _build_gh_error(args: Sequence[str], result: ProcessResult) -> GitWtError:
    """Return the error for the failed ``gh <args>``; the log gets the whole failure.

    A missing token, or one GitHub rejects, gives the ``gh auth login`` hint; any
    other failure gives gh's first error line. A repository with no remote on a
    GitHub host gh knows gives ``UnsupportedRemoteError``.
    """
    failure = proc.failure(f"gh {' '.join(args[:2])}", result)
    logger.warning("%s", failure)
    # Classify auth failures separately so users get the direct login hint.
    if result.returncode == AUTH_REQUIRED:
        msg = "gh is not authenticated; run: gh auth login"
    elif UNAUTHORIZED in result.stderr:
        msg = "GitHub rejected gh's token; run: gh auth login"
    else:
        reason = result.stderr.strip().partition("\n")[0].rstrip()
        msg = reason.removeprefix("gh: ") or failure
    # Signal unsupported remotes distinctly so provider fallback can advance.
    if NOT_ON_GITHUB in result.stderr:
        return UnsupportedRemoteError(msg)
    return GitWtError(msg)


def _gh_pr_view_selector(ref: ChangeRequestRef) -> str:
    """Return the CLI selector argument ``gh pr view`` accepts for ``ref``."""
    match ref:
        case ChangeRequestNumber(number=number) | ChangeRequestUrl(number=number):
            return str(number)
        case ChangeRequestHead(owner=owner, branch=branch):
            return f"{owner}:{branch}"


def _parse_github_repository(
    command: str,
    node: object,
    raw_output: str,
) -> RemoteRepository:
    """Return the ``RemoteRepository`` a JSON object holding nameWithOwner/url names."""
    url = get_nested_json_string(node, "url")
    host = urlsplit(url).netloc
    owner, _, name = get_nested_json_string(node, "nameWithOwner").partition("/")
    if not (host and owner and name):
        raise_unexpected_cli_output(command, raw_output)
    return RemoteRepository(host, f"{owner}/{name}", url)


def _parse_pull_request_commits(node: object) -> ChangeRequestCommits | None:
    """Return the change request commits one ``pr`` node describes."""
    number = get_nested_json_value(node, "number")
    if not isinstance(number, int):
        return None
    commits = get_nested_json_value(node, "commits", "nodes")
    oids = {get_nested_json_value(node, "headRefOid")}
    if isinstance(commits, list):
        oids.update(
            get_nested_json_value(commit, "commit", "oid") for commit in commits
        )
    closings = get_nested_json_value(node, "timelineItems", "nodes")
    closing = closings[-1] if isinstance(closings, list) and closings else None
    state = STATE_BY_NAME.get(
        get_nested_json_string(node, "state"),
        ChangeRequestState.UNKNOWN,
    )
    # A GitHub PR counts as landed when merged or closed directly by a commit.
    closed_by_commit = (
        get_nested_json_value(closing, "closer", "__typename") == "Commit"
    )
    landed = state is ChangeRequestState.MERGED or (
        state is ChangeRequestState.CLOSED and closed_by_commit
    )
    return ChangeRequestCommits(
        number,
        frozenset(oid for oid in oids if isinstance(oid, str)),
        state=state,
        url=get_nested_json_string(node, "url"),
        landed=landed,
    )


def _parse_pull_request_status(node: object) -> ChangeRequestStatus | None:
    """Return the status one ``pr`` node of the GraphQL response describes.

    Checks come from GitHub's combined state for the head commit.
    """
    number = get_nested_json_value(node, "number")
    if not isinstance(number, int):
        return None
    commits = get_nested_json_value(node, "commits", "nodes")
    head = commits[0] if isinstance(commits, list) and commits else None
    rollup = get_nested_json_string(head, "commit", "statusCheckRollup", "state")
    return ChangeRequestStatus(
        number=number,
        url=get_nested_json_string(node, "url"),
        state=STATE_BY_NAME.get(
            get_nested_json_string(node, "state"),
            ChangeRequestState.UNKNOWN,
        ),
        draft=get_nested_json_value(node, "isDraft") is True,
        review=REVIEW_BY_DECISION.get(
            get_nested_json_string(node, "reviewDecision"),
            ReviewDecision.NONE,
        ),
        checks=CHECKS_BY_STATE.get(rollup, ChecksState.NONE),
    )


class GitHubProvider(RepoProvider):
    """GitHub provider wrapping the ``gh`` CLI and GitHub's GraphQL API."""

    name = GITHUB
    display_name = "GitHub"
    cli_name = "gh"
    terms = GITHUB_TERMS
    set_default_repo_hint = "gh repo set-default"
    supports_repository_redirect = True

    @override
    def matches_repo_config(self, config_pairs: Mapping[str, str]) -> bool:
        """Return whether git config holds a ``gh-resolved`` marker."""
        return any(
            key.startswith("remote.") and key.endswith(".gh-resolved") and value
            for key, value in config_pairs.items()
        )

    @override
    def matches_env(self) -> bool:
        """Return whether GitHub CLI host/repo env vars are set."""
        return bool(os.environ.get("GH_HOST") or os.environ.get("GH_REPO"))

    @override
    def change_request_url(self, repo: RemoteRepository, number: int) -> str:
        """Return ``<repo.url>/pull/<number>``."""
        return f"{repo.url.rstrip('/')}/pull/{number}"

    @override
    def view_change_request(
        self,
        cwd: Path,
        ref: ChangeRequestRef,
    ) -> ChangeRequestView:
        """Return the pull request ``ref`` names via ``gh pr view``."""
        output = _gh_run(
            cwd,
            "pr",
            "view",
            _gh_pr_view_selector(ref),
            "--json",
            QUERY_PR_VIEW_JSON_FIELDS,
        ).stdout
        data = try_parse_json(output)
        number = get_nested_json_value(data, "number")
        url = get_nested_json_string(data, "url")
        head_ref = get_nested_json_string(data, "headRefName")
        if not isinstance(number, int) or not url or not head_ref:
            raise_unexpected_cli_output("gh pr view", output)
        return ChangeRequestView(
            number=number,
            url=url,
            author=get_nested_json_string(data, "author", "login"),
            head_ref=head_ref,
            head_owner=get_nested_json_string(data, "headRepositoryOwner", "login"),
            from_fork=get_nested_json_value(data, "isCrossRepository") is True,
        )

    @override
    def checkout_change_request(
        self,
        worktree: Path,
        number: int,
        branch: str,
        *,
        force: bool = False,
    ) -> None:
        """Check out pull request ``number`` on ``branch`` in ``worktree`` via ``gh``.

        ``branch`` is new, or with ``force``, reset to the pull request's latest
        head. Submodule recursion is disabled for git commands ``gh`` spawns.
        """
        gh = proc.executable("gh", GH_MISSING)
        argv = [gh, "pr", "checkout", str(number), "--branch", branch]
        if force:
            argv.append("--force")
        env = env_without_submodule_recursion()
        returncode = proc.stream(argv, cwd=worktree, env=env, detach=True)
        if returncode != 0:
            msg = f"gh pr checkout failed (exit {returncode})"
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
        """Return the 30 newest merged pull requests of each branch, newest first."""
        pick = f"states: [MERGED], first: 30, {QUERY_ORDER_NEWEST_FIRST}"
        fields = (
            "fragment pr on PullRequest { number headRefOid"
            " commits(first: 100) { nodes { commit { oid } } } }"
        )
        found = self._query_pull_requests_by_branch(
            GraphQLTarget(cwd, timeout=timeout, repository=repository),
            branches,
            pick,
            fields,
        )
        if found.unknown:
            raise GitWtError(found.problem or "gh could not look up every branch")
        return {
            branch: [
                pr
                for node in nodes
                if (pr := _parse_pull_request_commits(node)) is not None
            ]
            for branch, nodes in found.found.items()
        }

    def pull_requests_by_number(
        self,
        cwd: Path,
        pr_numbers: Sequence[int],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> dict[int, ChangeRequestCommits]:
        """Return each numbered pull request with its state, URL, and commits."""
        fields = (
            "fragment pr on PullRequest { number url state headRefOid"
            " commits(last: 100) { nodes { commit { oid } } }"
            " timelineItems(itemTypes: [CLOSED_EVENT], last: 1)"
            " { nodes { ... on ClosedEvent { closer { __typename } } } } }"
        )
        found = self._query_pull_requests_by_number(
            GraphQLTarget(cwd, timeout=timeout, repository=repository),
            pr_numbers,
            fields,
        )
        if found.unknown:
            raise GitWtError(found.problem or "gh could not look up every pull request")
        return {
            pr_number: pr
            for pr_number, node in found.found.items()
            if (pr := _parse_pull_request_commits(node)) is not None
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
        """Return what GitHub says about the pull request each checkout holds."""
        pr_numbers = sorted({checkout.number for checkout in checkouts})
        found = self.pull_requests_by_number(
            cwd,
            pr_numbers,
            timeout=timeout,
            repository=repository,
        )
        return match_provider_results_to_checkouts(checkouts, found, self.parse_url)

    def pull_request_statuses(
        self,
        cwd: Path,
        pr_numbers: Sequence[int],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> LookupResult[int, ChangeRequestStatus]:
        """Return where each numbered pull request stands."""
        found = self._query_pull_requests_by_number(
            GraphQLTarget(cwd, timeout=timeout, repository=repository),
            pr_numbers,
            QUERY_PR_STATUS_FIELDS,
        )
        statuses = {
            pr_number: pr
            for pr_number, node in found.found.items()
            if (pr := _parse_pull_request_status(node)) is not None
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
        """Return where the pull request each checkout holds stands, by branch."""
        pr_numbers = sorted({checkout.number for checkout in checkouts})
        result = self.pull_request_statuses(
            cwd,
            pr_numbers,
            timeout=timeout,
            repository=repository,
        )
        # gh resolves each number in its default repository.
        # Keep only the PRs that really belong to our checkouts.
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
        """Return the newest pull request, in any state, of each branch."""
        pick = f"first: 1, {QUERY_ORDER_NEWEST_FIRST}"
        found = self._query_pull_requests_by_branch(
            GraphQLTarget(cwd, timeout=timeout, repository=repository),
            branches,
            pick,
            QUERY_PR_STATUS_FIELDS,
        )
        statuses = {
            branch: pr
            for branch, nodes in found.found.items()
            if nodes and (pr := _parse_pull_request_status(nodes[0])) is not None
        }
        return LookupResult(statuses, found.unknown, found.problem)

    @override
    def repository(
        self,
        cwd: Path,
        *,
        timeout: float | None = None,
    ) -> RemoteRepository:
        """Return the host, path, and URL of the repository ``gh`` picks for ``cwd``."""
        args = ["repo", "view", "--json", "nameWithOwner,url"]
        output = _gh_run(cwd, *args, timeout=timeout).stdout
        return _parse_github_repository("gh repo view", try_parse_json(output), output)

    @override
    def resolve_repository_redirect(
        self,
        cwd: Path,
        host: str,
        repo_path: str,
        *,
        timeout: float | None = None,
    ) -> RemoteRepository | None:
        """Return the canonical repository ``repo_path`` on ``host`` resolves to.

        Follows GitHub repository renames and transfers. Returns ``None`` when
        GitHub reports the repository does not exist or ``repo_path`` is not
        ``owner/name``.
        """
        # GitHub repository paths are strictly owner/name.
        owner, _, name = repo_path.partition("/")
        if not owner or not name or "/" in name:
            return None
        args = [
            "api",
            "graphql",
            "--hostname",
            host,
            "-f",
            f"owner={owner}",
            "-f",
            f"name={name}",
            "-f",
            f"query={QUERY_REPO_REDIRECT}",
        ]
        result = _gh_run(cwd, *args, timeout=timeout, check=False)
        response = try_parse_json(result.stdout)
        node = get_nested_json_value(response, "data", "repository")
        errors = get_nested_json_value(response, "errors")
        only_not_found = (
            isinstance(errors, list)
            and bool(errors)
            and all(
                get_nested_json_value(error, "type") == "NOT_FOUND" for error in errors
            )
        )
        # Non-zero exit: treat pure NOT_FOUND as a deleted/missing repository.
        if result.returncode != 0:
            if node is None and only_not_found:
                return None
            raise _build_gh_error(args, result)
        data = get_nested_json_value(response, "data")
        if not isinstance(data, dict) or "repository" not in data:
            raise_unexpected_cli_output("gh api graphql", result.stdout)
        # Null repository on exit 0: raise non-NOT_FOUND GraphQL errors.
        if node is None:
            if isinstance(errors, list) and errors and not only_not_found:
                raise _build_gh_error(args, result)
            return None
        return _parse_github_repository("gh api graphql", node, result.stdout)

    def _query_pull_requests_by_number(
        self,
        target: GraphQLTarget,
        pr_numbers: Sequence[int],
        fields: str,
    ) -> LookupResult[int, object]:
        return self._run_repository_graphql_query(
            target,
            {f"n{index}": pr_number for index, pr_number in enumerate(pr_numbers)},
            lambda alias: QUERY_PR_BY_NUMBER.format(alias=alias),
            fields,
        )

    def _query_pull_requests_by_branch(
        self,
        target: GraphQLTarget,
        branches: Sequence[str],
        pick: str,
        fields: str,
    ) -> LookupResult[str, list[object]]:
        answer = self._run_repository_graphql_query(
            target,
            {f"b{index}": branch for index, branch in enumerate(branches)},
            lambda alias: QUERY_PRS_BY_HEAD_BRANCH.format(alias=alias, pick=pick),
            fields,
        )
        return extract_graphql_connection_nodes(answer)

    def _run_repository_graphql_query[K: (str, int)](
        self,
        target: GraphQLTarget,
        keys: Mapping[str, K],
        selection: Callable[[str], str],
        fields: str,
    ) -> LookupResult[K, object]:
        """Run one GraphQL query on ``target.repository`` (or what ``gh`` picks)."""
        if not keys:
            return LookupResult({})
        # Share one deadline across repo view and the GraphQL query.
        deadline = None if target.timeout is None else time.monotonic() + target.timeout
        repo = (
            self.repository(target.cwd, timeout=target.timeout)
            if target.repository is None
            else target.repository
        )
        owner, _, name = repo.path.partition("/")
        params = ", ".join(
            f"${alias}: {'String!' if isinstance(key, str) else 'Int!'}"
            for alias, key in keys.items()
        )
        selections = " ".join(selection(alias) for alias in keys)
        query = (
            f"query($owner: String!, $name: String!, {params}) "
            f"{{ repository(owner: $owner, name: $name) {{ {selections} }} }} {fields}"
        )
        args = ["api", "graphql", "--hostname", repo.host]
        args += ["-f", f"owner={owner}", "-f", f"name={name}", "-f", f"query={query}"]
        for alias, key in keys.items():
            args += ["-f" if isinstance(key, str) else "-F", f"{alias}={key}"]
        left = None if deadline is None else max(deadline - time.monotonic(), 0)
        result = _gh_run(target.cwd, *args, timeout=left, check=False)
        return parse_graphql_batch_result(
            GRAPHQL_BATCH,
            result,
            keys,
            lambda failed: _build_gh_error(args, failed),
        )
