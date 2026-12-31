# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Change request references, the branches they are checked out on, and their records.

``git-wt add --remote <ref>`` checks a pull or merge request out on
``<prefix>/<author>/<prefix>-<N>-<head>`` (``pr/…`` on GitHub, ``mr/…`` on
GitLab) and records it in that branch's section of the repository's git config.
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import override

from git_wt.external_clis import git
from git_wt.naming import is_valid_ref, sanitize_component

GITHUB = "github"
GITLAB = "gitlab"
FALLBACK_AUTHOR = "ghost"
URL_KEY = "git-wt-pr-url"
HEAD_KEY = "git-wt-pr-head"
OID_KEY = "git-wt-pr-oid"
PROJECT_ID_KEY = "git-wt-pr-project-id"
KEYS = (URL_KEY, HEAD_KEY, OID_KEY, PROJECT_ID_KEY)
CR_KEYS_REGEXP = rf"^branch\..+\.({'|'.join(KEYS)})$"


@dataclass(frozen=True)
class ProviderTerms:
    """User-facing naming a repository provider uses for its review requests."""

    prefix: str
    symbol: str
    noun: str
    plural: str


GITHUB_TERMS = ProviderTerms("pr", "#", "pull request", "pull requests")
GITLAB_TERMS = ProviderTerms("mr", "!", "merge request", "merge requests")
TERMS_BY_PROVIDER: Mapping[str, ProviderTerms] = {
    GITHUB: GITHUB_TERMS,
    GITLAB: GITLAB_TERMS,
}


def terms_for_provider(provider: str | None) -> ProviderTerms:
    """Return the user-facing terms for ``provider``, defaulting to GitHub's."""
    if provider is None:
        return GITHUB_TERMS
    return TERMS_BY_PROVIDER.get(provider, GITHUB_TERMS)


_NUMBER_FORMS = (
    re.compile(r"(?P<prefix>[#!])?(?P<num>[0-9]+)"),
    re.compile(r"(?P<prefix>pr|mr)-(?P<num>[0-9]+)(?:-[^/]*)?", re.IGNORECASE),
    re.compile(r"(?P<prefix>pr|mr)/[^/]+/(?P=prefix)-(?P<num>[0-9]+)(?:-[^/]*)?"),
)
_NUMBER_PREFIX_PROVIDERS: Mapping[str, str] = {
    "#": GITHUB,
    "pr": GITHUB,
    "!": GITLAB,
    "mr": GITLAB,
}
_GITHUB_URL = re.compile(
    r"https?://([^/\s]+)/([^/\s]+/[^/\s]+)/pull/([0-9]+)(?:[/?#]\S*)?",
    re.IGNORECASE,
)
_GITLAB_DASH_URL = re.compile(
    r"https?://([^/\s]+)/([^/\s]+(?:/[^/\s]+)+)/-/merge_requests/([0-9]+)(?:[/?#]\S*)?",
    re.IGNORECASE,
)
_GITLAB_LEGACY_URL = re.compile(
    r"https?://([^/\s]+)/([^/\s]+(?:/[^/\s]+)+)/merge_requests/([0-9]+)(?:[/?#]\S*)?",
    re.IGNORECASE,
)
# Matches GitHub `owner:branch` and GitLab `group/project:branch` fork labels.
_NAMESPACE_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9._-]*"
_HEAD = re.compile(rf"({_NAMESPACE_SEGMENT}(?:/{_NAMESPACE_SEGMENT})*):(\S+)")


@dataclass(frozen=True)
class ChangeRequestNumber:
    """A change request named by number (``1234``, ``#1234``, ``!1234``, ``mr-1``)."""

    number: int

    def describe(self, terms: ProviderTerms = GITHUB_TERMS) -> str:
        """Return how messages name it (e.g. ``pull request #1234``)."""
        return f"{terms.noun} {terms.symbol}{self.number}"

    @override
    def __str__(self) -> str:
        """Return how messages name it using the default terminology."""
        return self.describe()

    def matches(self, checkout: "ChangeRequestCheckout") -> bool:
        """Return whether ``checkout`` holds this change request, by number."""
        return checkout.number == self.number


@dataclass(frozen=True)
class ChangeRequestUrl:
    """A change request URL, with host and repo path in lowercase.

    ``repo_path`` holds ``owner/repo`` for GitHub or ``group[/subgroup...]/project``
    for GitLab.
    """

    provider: str
    host: str
    repo_path: str
    number: int

    @property
    def terms(self) -> ProviderTerms:
        """Return the provider-native terms for this URL's provider."""
        return terms_for_provider(self.provider)

    @override
    def __str__(self) -> str:
        """Return how messages name it (e.g. ``pull request #1234``)."""
        return f"{self.terms.noun} {self.terms.symbol}{self.number}"

    @property
    def repository(self) -> str:
        """Return ``host/repo_path``."""
        return f"{self.host}/{self.repo_path}"

    @property
    def identity(self) -> tuple[str, str]:
        """Return ``(host, repo_path)`` in lowercase for repository comparison."""
        return (self.host, self.repo_path)

    def matches(self, checkout: "ChangeRequestCheckout") -> bool:
        """Return whether ``checkout`` holds this change request, by URL."""
        return checkout.url == self


@dataclass(frozen=True)
class ChangeRequestHead:
    """A change request named by fork head label (``owner:branch``/``path:branch``)."""

    owner: str
    branch: str

    @override
    def __str__(self) -> str:
        """Return how messages name it: ``alice:feature``."""
        return f"{self.owner}:{self.branch}"

    def matches(self, checkout: "ChangeRequestCheckout") -> bool:
        """Return whether ``checkout`` holds this change request, by head label.

        The owner/path prefix is compared ignoring case; a single-segment owner
        also matches a GitLab fork path sharing that top-level namespace. The
        branch matches exactly:

            alice:feature, recorded alice:feature      -> True
            ALICE:feature, recorded alice:feature      -> True
            alice:feature, recorded alice/app:feature  -> True
            alice:Feature, recorded alice:feature      -> False
            alice:feature, recorded feature            -> False   (same-repo head)
        """
        owner, colon, branch = checkout.head.partition(":")
        return (
            bool(colon)
            and branch == self.branch
            and fork_owner_matches(owner, self.owner)
        )


type ChangeRequestRef = ChangeRequestNumber | ChangeRequestUrl | ChangeRequestHead


@dataclass(frozen=True)
class ChangeRequestCheckout:
    """A branch that holds a change request, as recorded in its git config section.

    Attributes:
        branch: The local branch, such as ``pr/alice/pr-7-feature`` or
            ``mr/alice/mr-7-feature``.
        url: The change request's parsed URL.
        head: The head label: ``owner:branch`` or ``group/repo:branch`` for a fork,
            or the branch alone for one from the repository itself.
        oid: The commit the branch pointed at right after checkout.
        project_id: Immutable provider project ID recorded on checkout, when the
            provider supplies one.

    """

    branch: str
    url: ChangeRequestUrl
    head: str
    oid: str | None = None
    project_id: str | None = None

    @property
    def number(self) -> int:
        """Return the change request's number."""
        return self.url.number

    @property
    def provider(self) -> str:
        """Return the provider name recorded by this checkout's URL."""
        return self.url.provider

    @property
    def terms(self) -> ProviderTerms:
        """Return the provider-native terminology for this checkout."""
        return self.url.terms

    @property
    def worktree_id(self) -> str:
        """Return the provider-native worktree ID (``pr-<N>`` or ``mr-<N>``)."""
        return worktree_id(self.number, prefix=self.terms.prefix)

    def has_same_repo_head(self, name: str) -> bool:
        """Return whether the change request's head is branch ``name`` of this repo.

        head fix-typo, name fix-typo       -> True
        head fix-typo, name feature        -> False
        head alice:feature, name feature   -> False   (from a fork)
        """
        return fork_owner(self.head) is None and self.head == name


def parse(text: str) -> ChangeRequestRef | None:
    """Return the change request ``text`` names, or ``None`` for a plain name."""
    # Full GitHub or GitLab URL: parsed first because URLs also contain colons.
    url = parse_url(text)
    if url is not None:
        return url
    # Numbered reference: 123, #123, !123, pr-123, mr-123, or branch path.
    for form in _NUMBER_FORMS:
        match = form.fullmatch(text)
        if match:
            return ChangeRequestNumber(int(match["num"]))
    # Fork head label: owner:branch or group/project:branch.
    match = _HEAD.fullmatch(text)
    if match and is_valid_ref(match[2]):
        return ChangeRequestHead(match[1], match[2])
    return None


def infer_provider_from_number_ref(text: str) -> str | None:
    """Return the provider implied by a numbered reference, or ``None``.

    ``#7``, ``pr-7``, and ``pr/alice/pr-7-fix`` hint GitHub; ``!7``, ``mr-7``,
    and ``mr/bob/mr-7-fix`` hint GitLab; bare ``7`` and other inputs return
    ``None``.
    """
    for form in _NUMBER_FORMS:
        match = form.fullmatch(text)
        if match is not None:
            prefix = match["prefix"]
            return None if prefix is None else _NUMBER_PREFIX_PROVIDERS[prefix.lower()]
    return None


def parse_url(text: str) -> ChangeRequestUrl | None:
    """Return the change request URL ``text``, or ``None`` when it is not one."""
    for provider, pattern in (
        (GITHUB, _GITHUB_URL),
        (GITLAB, _GITLAB_DASH_URL),
        (GITLAB, _GITLAB_LEGACY_URL),
    ):
        match = pattern.fullmatch(text)
        if match is not None:
            host, repo_path, number = match.groups()
            # GitLab reserves `-` as a URL separator, never as a path segment.
            if provider == GITLAB and "-" in repo_path.split("/"):
                continue
            return ChangeRequestUrl(
                provider,
                host.lower(),
                repo_path.lower(),
                int(number),
            )
    return None


def worktree_id(number: int, *, prefix: str = GITHUB_TERMS.prefix) -> str:
    """Return the worktree ID of change request ``number``'s worktree.

    7, prefix="pr"  -> pr-7
    7, prefix="mr"  -> mr-7
    """
    return f"{prefix}-{number}"


def branch_name(
    number: int,
    author: str,
    head: str,
    head_owner: str,
    *,
    prefix: str = GITHUB_TERMS.prefix,
) -> str:
    """Return ``<prefix>/<author>/<prefix>-<N>-<head>`` for change request ``number``.

    ``author`` and ``head``, the change request's head branch, are sanitized.
    Without an author, the head repository's owner stands in; a head with no usable
    characters leaves ``<prefix>-<N>``.
    """
    owner = sanitize_component(author or head_owner) or FALLBACK_AUTHOR
    leaf = "-".join(
        part
        for part in (
            worktree_id(number, prefix=prefix),
            sanitize_component(head),
        )
        if part
    )
    return f"{prefix}/{owner}/{leaf}"


def config_entries(
    branch: str,
    url: str,
    head: str,
    oid: str,
) -> list[tuple[str, str]]:
    """Return the git config keys and values that record a checkout on ``branch``."""
    return [
        (git.branch_config_key(branch, URL_KEY), url),
        (git.branch_config_key(branch, HEAD_KEY), head),
        (git.branch_config_key(branch, OID_KEY), oid),
    ]


def record_checkout(main: Path, branch: str, url: str, head: str, oid: str) -> None:
    """Record in main/'s git config that ``branch`` holds the change request at ``url``.

    branch pr/alice/pr-7-feature, head alice:feature, oid abc123
        -> branch.pr/alice/pr-7-feature.git-wt-pr-url  = <url>
           branch.pr/alice/pr-7-feature.git-wt-pr-head = alice:feature
           branch.pr/alice/pr-7-feature.git-wt-pr-oid  = abc123
    """
    for key, value in config_entries(branch, url, head, oid):
        git.config_set(main, key, value)


def record_checkout_project_id(main: Path, branch: str, project_id: str) -> None:
    """Record ``project_id`` as the immutable repository ID for ``branch``."""
    git.config_set(main, git.branch_config_key(branch, PROJECT_ID_KEY), project_id)


def record_checkout_url(main: Path, branch: str, url: str) -> None:
    """Record ``url`` as the change request URL ``branch`` holds.

    branch pr/alice/pr-7-feature, url https://github.com/o/new/pull/7
        -> branch.pr/alice/pr-7-feature.git-wt-pr-url = https://github.com/o/new/pull/7
    """
    git.config_set(main, git.branch_config_key(branch, URL_KEY), url)


def record_checkout_oid(main: Path, branch: str, oid: str) -> None:
    """Record ``oid`` as the commit ``branch``'s change request is now checked out at.

    branch pr/alice/pr-7-feature, oid def456
        -> branch.pr/alice/pr-7-feature.git-wt-pr-oid = def456
    """
    git.config_set(main, git.branch_config_key(branch, OID_KEY), oid)


def checkouts(pairs: Mapping[str, str]) -> dict[str, ChangeRequestCheckout]:
    """Return the checkouts recorded in the git config ``pairs``, by branch.

    Other keys are ignored, and a branch without a valid URL or a head is skipped.
    """
    # Group branch.<name>.git-wt-pr-* entries by branch name.
    fields: dict[str, dict[str, str]] = {}
    for key, value in pairs.items():
        branch, _, name = key.removeprefix("branch.").rpartition(".")
        if key.startswith("branch.") and name in KEYS:
            fields.setdefault(branch, {})[name] = value
    # Keep only complete records that have both a parseable URL and a head label.
    found: dict[str, ChangeRequestCheckout] = {}
    for branch, values in fields.items():
        url = parse_url(values.get(URL_KEY, ""))
        head = values.get(HEAD_KEY, "")
        if url is not None and head:
            found[branch] = ChangeRequestCheckout(
                branch,
                url,
                head,
                values.get(OID_KEY) or None,
                values.get(PROJECT_ID_KEY) or None,
            )
    return found


def head_label(head: str, owner: str, *, from_fork: bool) -> str:
    """Return the fork head label: ``owner:branch`` from a fork, else ``branch``."""
    return f"{owner}:{head}" if from_fork else head


def fork_owner_matches(
    source: str,
    query: str,
    *,
    allow_namespace: bool = True,
) -> bool:
    """Return whether fork ``source`` matches ``query`` ignoring case.

    Matches exact paths (``alice`` or ``alice/app``) and, when ``allow_namespace``
    is true and ``query`` has no slash, matches the top-level namespace of a
    nested fork path (``alice`` matching ``alice/app``).
    """
    if not source:
        return False
    # Exact owner or full fork path match (case-insensitive).
    if source.casefold() == query.casefold():
        return True
    # Top-level namespace shorthand: `alice` matches `alice/app` for forks.
    if allow_namespace and "/" not in query:
        return source.partition("/")[0].casefold() == query.casefold()
    return False


def fork_owner(head: str) -> str | None:
    """Return the owner/path of the fork the head label ``head`` comes from.

    ``None`` for a change request from the repository itself; empty when the
    provider no longer knows the fork's owner.
    """
    owner, colon, _ = head.partition(":")
    return owner if colon else None
