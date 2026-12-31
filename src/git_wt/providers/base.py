# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Normalized models, shared GraphQL helpers, and the ``RepoProvider`` protocol."""

import json
import os
import re
import shutil
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum, auto
from pathlib import Path
from typing import NoReturn, Protocol
from urllib.parse import urlsplit

from git_wt.change_requests import (
    ChangeRequestCheckout,
    ChangeRequestRef,
    ChangeRequestUrl,
    ProviderTerms,
    parse_url,
)
from git_wt.errors import GitWtError
from git_wt.log import logger
from git_wt.proc import ProcessResult


class ChangeRequestState(StrEnum):
    """Normalized lifecycle state of a pull or merge request."""

    OPEN = auto()
    MERGED = auto()
    CLOSED = auto()
    UNKNOWN = auto()


class ChecksState(StrEnum):
    """Summary of a change request's CI / status checks."""

    NONE = auto()
    PASSING = auto()
    PENDING = auto()
    FAILING = auto()


class ReviewDecision(StrEnum):
    """Normalized review/approval state of an open change request."""

    NONE = ""
    APPROVED = "approved"
    CHANGES_REQUESTED = "changes requested"
    REVIEW_REQUIRED = "review required"


@dataclass(frozen=True)
class ChangeRequestCommits:
    """One change request, as the merged and landed checks read it.

    Attributes:
        number: The change request's number (PR number or MR IID).
        commits: Its head commit plus the commits the provider lists for it.
        state: Normalized lifecycle state; filled by checkout lookups.
        url: The change request's web URL; filled by checkout lookups.
        landed: Whether it merged, or closed by landing (e.g. a commit pushed
            to base closed it on GitHub).

    """

    number: int
    commits: frozenset[str]
    state: ChangeRequestState = ChangeRequestState.UNKNOWN
    url: str = ""
    landed: bool = False


@dataclass(frozen=True)
class ChangeRequestView:
    """What a provider reports about a change request, enough to check it out.

    Attributes:
        number: The change request's number (PR number or MR IID).
        url: The change request's web URL.
        author: The author's username; empty when unavailable (e.g. deleted user).
        head_ref: The source branch name, such as ``feature``.
        head_owner: The fork owner or full project path, or the target repo owner.
        from_fork: Whether the source branch lives in a fork.
        repo_id: Immutable provider ID of the target repository, when available.

    """

    number: int
    url: str
    author: str
    head_ref: str
    head_owner: str
    from_fork: bool
    repo_id: str | None = None


@dataclass(frozen=True)
class ChangeRequestStatus:
    """Where a change request stands: state, draft flag, review, and CI checks."""

    number: int
    url: str
    state: ChangeRequestState
    draft: bool
    review: ReviewDecision
    checks: ChecksState


@dataclass(frozen=True)
class RemoteRepository:
    """A hosted repository's host, full path, canonical URL, and optional stable ID."""

    host: str
    path: str
    url: str
    repo_id: str | None = None

    @property
    def identity(self) -> tuple[str, str]:
        """Return ``(host, path)`` in lowercase for repository comparison."""
        return (self.host.lower(), self.path.lower())


@dataclass(frozen=True)
class LookupResult[K, V]:
    """What a lookup found, by key, and the keys whose answer is unknown.

    ``problem`` says why keys are unknown, when the provider gave a reason; empty
    otherwise.
    """

    found: dict[K, V]
    unknown: frozenset[K] = frozenset()
    problem: str = ""


@dataclass(frozen=True)
class GraphQLTarget:
    """Target working directory, optional deadline budget, and pre-resolved repo."""

    cwd: Path
    timeout: float | None = None
    repository: RemoteRepository | None = None


@dataclass(frozen=True)
class GraphQLBatchConfig:
    """Provider-specific response parsing options for batched GraphQL queries."""

    command: str
    root_field: str
    ignore_not_found: bool = False


def find_change_request_containing_commit(
    items: Iterable[ChangeRequestCommits],
    commit: str,
) -> ChangeRequestCommits | None:
    """Return the first of ``items`` whose commits include ``commit``."""
    return next((item for item in items if commit in item.commits), None)


def match_provider_results_to_checkouts[P: (ChangeRequestCommits, ChangeRequestStatus)](
    checkouts: Iterable[ChangeRequestCheckout],
    found: Mapping[int, P],
    url_parser: Callable[[str], ChangeRequestUrl | None] = parse_url,
) -> dict[str, P]:
    """Return the change request in ``found`` each checkout holds, by branch.

    A checkout is kept only when the provider's returned URL parses to the same
    canonical URL recorded for that checkout.
    """
    return {
        checkout.branch: item
        for checkout in checkouts
        if (item := found.get(checkout.number)) is not None
        and url_parser(item.url) == checkout.url
    }


_SCP_REMOTE_RE = re.compile(r"^(?:[^/@\s]+@)?([^/:\s]+):.+")


def extract_remote_host(url: str) -> str | None:
    """Return the lowercase host of git remote ``url``, or ``None`` for local paths.

    Examples:
        https://github.com/org/app.git        -> github.com
        ssh://git@gitlab.corp.com:22/g/p.git  -> gitlab.corp.com
        git@gitlab.com:org/sub/app.git        -> gitlab.com
        /srv/origin.git                       -> None
        file:///srv/origin.git                -> None

    """
    # Standard URL with scheme (https://, ssh://); ignore file:// and malformed hosts.
    if "://" in url:
        try:
            parsed = urlsplit(url)
            hostname = parsed.hostname
        except ValueError:
            return None
        if parsed.scheme.lower() == "file":
            return None
        return hostname.lower() if hostname is not None and hostname else None
    # Local filesystem path: no remote host.
    if url.startswith(("/", "./", "../", "~")):
        return None
    # SCP-style SSH remote: [user@]host:path.
    match = _SCP_REMOTE_RE.fullmatch(url)
    if match is None:
        return None
    host = match.group(1)
    return host.lower() if isinstance(host, str) else None


def host_matches_brand(host: str, brand: str) -> bool:
    """Return whether ``host`` names ``brand`` (e.g. ``github.com`` or ``gitlab.corp``).

    Matches ``<brand>.com`` and any dot-separated label equal to ``brand`` (such as
    ``gitlab.company.com`` or ``corp.github.internal``).
    """
    labels = host.lower().split(".")
    return brand in labels


def env_without_submodule_recursion(
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Return git-wt's environment with git told to leave submodules alone.

    Adds ``submodule.recurse=false`` after any git config already in the
    environment, ``git -c`` settings included. Any ``extra`` entries are applied
    on top.
    """
    env = dict(os.environ)
    if extra is not None:
        env.update(extra)
    # Adds the setting the way `git -c` does: git reads GIT_CONFIG_PARAMETERS as
    # extra -c settings, and a later one wins, e.g.
    # 'core.abbrev=12' -> 'core.abbrev=12' 'submodule.recurse=false'.
    parameters = env.get("GIT_CONFIG_PARAMETERS", "")
    env["GIT_CONFIG_PARAMETERS"] = f"{parameters} 'submodule.recurse=false'".lstrip()
    return env


def try_parse_json(output: str) -> object:
    """Return ``output`` parsed as JSON, or ``None`` when it is not JSON."""
    try:
        return json.loads(output)
    except ValueError:
        return None


def raise_unexpected_cli_output(command: str, output: str) -> NoReturn:
    """Log what ``command`` printed, then raise that its output was unexpected."""
    logger.warning("%s printed: %r", command, output[:200])
    msg = f"{command} printed unexpected output"
    raise GitWtError(msg)


def get_nested_json_value(value: object, *keys: str) -> object:
    """Follow ``keys`` through nested JSON objects; ``None`` when one is missing."""
    for key in keys:
        value = value.get(key) if isinstance(value, dict) else None
    return value


def get_nested_json_string(value: object, *keys: str) -> str:
    """Follow ``keys`` through nested JSON objects; return string value or ``""``."""
    found = get_nested_json_value(value, *keys)
    return found if isinstance(found, str) else ""


def graphql_error_message(response: object) -> str | None:
    """Return the first message from a GraphQL ``errors`` array, if present."""
    errors = get_nested_json_value(response, "errors")
    if not isinstance(errors, list) or not errors:
        return None
    for error in errors:
        message = get_nested_json_string(error, "message")
        if message:
            return message
    return "GraphQL API returned an error"


def extract_graphql_alias_errors(
    response: object,
    root_field: str,
    aliases: Collection[str],
    *,
    ignore_not_found: bool = False,
) -> tuple[frozenset[str], str] | None:
    """Return aliases named by GraphQL errors under ``root_field``, and first message.

    With ``root_field="repository"`` and ``aliases={"n0", "n1"}``:

        error on repository.n0, "no access"  -> ({"n0"}, "no access")
        NOT_FOUND on repository.n1 (ignored) -> (frozenset(), "")
        no errors                            -> None
        error on unknown alias or no alias   -> None
    """
    errors = get_nested_json_value(response, "errors")
    if not isinstance(errors, list) or not errors:
        return None
    unknown: set[str] = set()
    problem = ""
    for error in errors:
        match get_nested_json_value(error, "path"):
            # Ignored NOT_FOUND alias error (missing GitHub PR): omit quietly.
            case [field, str()] if (
                ignore_not_found
                and field == root_field
                and get_nested_json_value(error, "type") == "NOT_FOUND"
            ):
                pass
            # Error tied to a specific batch alias: mark only that alias unknown.
            case [field, str() as alias, *_] if (
                field == root_field and alias in aliases
            ):
                unknown.add(alias)
                problem = problem or get_nested_json_string(error, "message")
            # Top-level or unrecognized error: abort partial recovery for this batch.
            case _:
                return None
    return frozenset(unknown), problem


def extract_graphql_connection_nodes(
    result: LookupResult[str, object],
) -> LookupResult[str, list[object]]:
    """Unwrap each connection object's ``nodes`` list from a batched branch result."""
    found: dict[str, list[object]] = {}
    for branch, node in result.found.items():
        nodes = get_nested_json_value(node, "nodes")
        found[branch] = list(nodes) if isinstance(nodes, list) else []
    return LookupResult(found, result.unknown, result.problem)


def parse_graphql_batch_result[K: (str, int)](
    config: GraphQLBatchConfig,
    result: ProcessResult,
    keys: Mapping[str, K],
    on_error: Callable[[ProcessResult], GitWtError],
) -> LookupResult[K, object]:
    """Decode one batched GraphQL response, separating partial alias errors."""
    response = try_parse_json(result.stdout)
    root_data = get_nested_json_value(response, "data", config.root_field)
    errors = get_nested_json_value(response, "errors")
    has_errors = isinstance(errors, list) and bool(errors)
    unknown, problem = frozenset[str](), ""
    # Non-zero exit or GraphQL errors: isolate per-alias failures when possible.
    if result.returncode != 0 or has_errors:
        failures = (
            extract_graphql_alias_errors(
                response,
                config.root_field,
                keys,
                ignore_not_found=config.ignore_not_found,
            )
            if has_errors
            else None
        )
        # Global failure or missing root object: surface the CLI or GraphQL error.
        if failures is None or not isinstance(root_data, dict):
            if result.returncode != 0:
                raise on_error(result)
            err_msg = graphql_error_message(response)
            raise GitWtError(err_msg or f"{config.command} failed")
        unknown, problem = failures
        if unknown:
            logger.warning(
                "%s could not answer %s: %s",
                config.command,
                sorted(unknown),
                problem,
            )
    # Missing root object on a clean exit indicates unexpected CLI output.
    if not isinstance(root_data, dict):
        raise_unexpected_cli_output(config.command, result.stdout)
    return LookupResult(
        {
            key: root_data.get(alias)
            for alias, key in keys.items()
            if alias not in unknown
        },
        frozenset(keys[alias] for alias in unknown),
        problem,
    )


class RepoProvider(Protocol):
    """A hosted git repository service (such as GitHub or GitLab)."""

    name: str
    display_name: str
    cli_name: str
    terms: ProviderTerms
    set_default_repo_hint: str
    supports_repository_redirect: bool

    def is_available(self) -> bool:
        """Return whether the provider's CLI is on PATH."""
        return shutil.which(self.cli_name) is not None

    def matches_remote_url(self, url: str) -> bool:
        """Return whether remote ``url`` clearly belongs to this provider."""
        host = extract_remote_host(url)
        return host is not None and host_matches_brand(host, self.name)

    def matches_repo_config(self, config_pairs: Mapping[str, str]) -> bool:
        """Return whether repo git config carries a marker for this provider."""
        ...

    def matches_env(self) -> bool:
        """Return whether environment variables target this provider."""
        ...

    def parse_url(self, text: str) -> ChangeRequestUrl | None:
        """Return the parsed URL when ``text`` belongs to this provider, else None."""
        parsed = parse_url(text)
        return parsed if parsed is not None and parsed.provider == self.name else None

    def change_request_url(self, repo: RemoteRepository, number: int) -> str:
        """Return the canonical web URL for change request ``number`` in ``repo``."""
        ...

    def view_change_request(
        self,
        cwd: Path,
        ref: ChangeRequestRef,
    ) -> ChangeRequestView:
        """Return metadata for the change request ``ref`` names."""
        ...

    def checkout_change_request(
        self,
        worktree: Path,
        number: int,
        branch: str,
        *,
        force: bool = False,
    ) -> None:
        """Check out change request ``number`` on ``branch`` in ``worktree``."""
        ...

    def merged_change_requests(
        self,
        cwd: Path,
        branches: Sequence[str],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> dict[str, list[ChangeRequestCommits]]:
        """Return recent merged change requests for each branch in ``branches``."""
        ...

    def change_requests_for_checkouts(
        self,
        cwd: Path,
        checkouts: Sequence[ChangeRequestCheckout],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> dict[str, ChangeRequestCommits]:
        """Return commit and landing info for each checkout, keyed by branch."""
        ...

    def change_request_statuses_for_checkouts(
        self,
        cwd: Path,
        checkouts: Sequence[ChangeRequestCheckout],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> LookupResult[str, ChangeRequestStatus]:
        """Return the status of each checkout's change request, keyed by branch."""
        ...

    def change_request_statuses_for_branches(
        self,
        cwd: Path,
        branches: Sequence[str],
        *,
        timeout: float | None = None,
        repository: RemoteRepository | None = None,
    ) -> LookupResult[str, ChangeRequestStatus]:
        """Return the newest change request status for each branch in ``branches``."""
        ...

    def repository(
        self,
        cwd: Path,
        *,
        timeout: float | None = None,
    ) -> RemoteRepository:
        """Return metadata for the repository this provider resolves for ``cwd``."""
        ...

    def resolve_repository_redirect(
        self,
        cwd: Path,
        host: str,
        repo_path: str,
        *,
        timeout: float | None = None,
    ) -> RemoteRepository | None:
        """Return the canonical repository ``repo_path`` on ``host`` redirects to."""
        ...
