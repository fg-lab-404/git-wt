# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for change request references, branch names, and recorded checkouts."""

import pytest

from git_wt.change_requests import (
    GITHUB,
    GITHUB_TERMS,
    GITLAB,
    GITLAB_TERMS,
    PROJECT_ID_KEY,
    ChangeRequestCheckout,
    ChangeRequestHead,
    ChangeRequestNumber,
    ChangeRequestRef,
    ChangeRequestUrl,
    branch_name,
    checkouts,
    config_entries,
    head_label,
    infer_provider_from_number_ref,
    parse,
    worktree_id,
)
from git_wt.external_clis import git
from git_wt.naming import validate_ref
from tests.conftest import FORK_PR_BRANCH, SAME_REPO_PR_BRANCH

FORK = ChangeRequestCheckout(
    FORK_PR_BRANCH,
    ChangeRequestUrl(GITHUB, "github.com", "o/r", 7),
    "alice:feature",
)
SAME_REPO = ChangeRequestCheckout(
    SAME_REPO_PR_BRANCH,
    ChangeRequestUrl(GITHUB, "github.com", "o/r", 8),
    "gh/bob/8/head",
)
GITLAB_FORK = ChangeRequestCheckout(
    "mr/alice/mr-12-feature",
    ChangeRequestUrl(GITLAB, "gitlab.com", "org/sub/app", 12),
    "alice/app:feature",
    project_id="99",
)


@pytest.mark.parametrize(
    ("text", "ref"),
    [
        ("1234", ChangeRequestNumber(1234)),
        ("#1234", ChangeRequestNumber(1234)),
        ("!1234", ChangeRequestNumber(1234)),
        ("pr-1234", ChangeRequestNumber(1234)),
        ("PR-7", ChangeRequestNumber(7)),
        ("mr-1234", ChangeRequestNumber(1234)),
        ("MR-7", ChangeRequestNumber(7)),
        ("pr-1234-add-a-cool-feature", ChangeRequestNumber(1234)),
        ("mr-1234-add-a-cool-feature", ChangeRequestNumber(1234)),
        ("pr/your-name/pr-1234-add-a-cool-feature", ChangeRequestNumber(1234)),
        ("mr/your-name/mr-1234-add-a-cool-feature", ChangeRequestNumber(1234)),
        (
            "https://github.com/org/app/pull/1234",
            ChangeRequestUrl(GITHUB, "github.com", "org/app", 1234),
        ),
        (
            "https://GitHub.com/Org/App/pull/1234/files",
            ChangeRequestUrl(GITHUB, "github.com", "org/app", 1234),
        ),
        (
            "https://github.com/o/r/pull/7?w=1",
            ChangeRequestUrl(GITHUB, "github.com", "o/r", 7),
        ),
        (
            "https://github.com/o/r/pull/7#discussion_r9",
            ChangeRequestUrl(GITHUB, "github.com", "o/r", 7),
        ),
        (
            "http://ghe.example.com/o/r/pull/7",
            ChangeRequestUrl(GITHUB, "ghe.example.com", "o/r", 7),
        ),
        (
            "https://gitlab.com/org/app/-/merge_requests/42",
            ChangeRequestUrl(GITLAB, "gitlab.com", "org/app", 42),
        ),
        (
            "https://GitLab.com/Org/Team/Sub/App/-/merge_requests/42/diffs?view=inline#note_1",
            ChangeRequestUrl(GITLAB, "gitlab.com", "org/team/sub/app", 42),
        ),
        (
            "https://gitlab.example.com/org/app/merge_requests/42",
            ChangeRequestUrl(GITLAB, "gitlab.example.com", "org/app", 42),
        ),
        (
            "your-name:Add-a-cool-feature",
            ChangeRequestHead("your-name", "Add-a-cool-feature"),
        ),
        ("alice:gh/alice/7/head", ChangeRequestHead("alice", "gh/alice/7/head")),
        ("alice/app:feature", ChangeRequestHead("alice/app", "feature")),
        ("org/sub/app:fix/login", ChangeRequestHead("org/sub/app", "fix/login")),
    ],
)
def test_change_request_references(text: str, ref: ChangeRequestRef) -> None:
    """Numbers, pr-/mr-<N> names, GitHub/GitLab URLs, and fork labels parse cleanly."""
    assert parse(text) == ref


@pytest.mark.parametrize(
    "text",
    [
        "feat",
        "release/2.4.0",
        "gh/bob/8/head",
        "u/test/7",
        "12-fix",
        "pr-",
        "mr-",
        "pr-x",
        "mr-x",
        "#",
        "!",
        ":x",
        "x:",
        "-a:b",
        "a:b:c",
        "a//b:feat",
        "git@github.com:o/r.git",
        "/issues/7",
        "github.com/o/r/pull/7",
        "https://github.com/o/r/issues/7",
        "https://gitlab.com/org/app/-/issues/7",
        "https://gitlab.com/org/-/merge_requests/7",
        "pr-7-x/y",
        "pr/a/pr-7-x/y",
        "pr/a/mr-7",
        "\u0663",
    ],
)
def test_plain_names(text: str) -> None:
    """Anything else is a plain worktree name."""
    assert parse(text) is None


@pytest.mark.parametrize(
    ("ref", "description"),
    [
        (ChangeRequestNumber(7), "pull request #7"),
        (ChangeRequestUrl(GITHUB, "github.com", "o/r", 7), "pull request #7"),
        (ChangeRequestUrl(GITLAB, "gitlab.com", "g/s/p", 7), "merge request !7"),
        (ChangeRequestHead("alice", "feature"), "alice:feature"),
    ],
)
def test_ref_str_and_describe(
    ref: ChangeRequestRef,
    description: str,
) -> None:
    """References format using their provider's native terminology."""
    assert str(ref) == description
    assert ChangeRequestNumber(7).describe(GITLAB_TERMS) == "merge request !7"
    assert ChangeRequestNumber(7).describe(GITHUB_TERMS) == "pull request #7"


@pytest.mark.parametrize(
    ("number", "author", "head", "prefix", "branch"),
    [
        (
            1234,
            "your-name",
            "Add-a-cool-feature",
            "pr",
            "pr/your-name/pr-1234-add-a-cool-feature",
        ),
        (8, "bob", "gh/bob/8/head", "pr", "pr/bob/pr-8-gh-bob-8-head"),
        (
            9,
            "app/dependabot",
            "dependabot/npm_and_yarn/x-1.2",
            "pr",
            "pr/app-dependabot/pr-9-dependabot-npm-and-yarn-x-1-2",
        ),
        (11, "Alice", "🚀", "pr", "pr/alice/pr-11"),
        (12, "bob", "修复-登录", "pr", "pr/bob/pr-12-修复-登录"),
        (42, "alice", "fix/login", "mr", "mr/alice/mr-42-fix-login"),
    ],
)
def test_branch_names(
    number: int,
    author: str,
    head: str,
    prefix: str,
    branch: str,
) -> None:
    """Return ``<prefix>/<author>/<prefix>-<N>-<head>``, sanitized as a valid ref."""
    assert branch_name(number, author, head, "o", prefix=prefix) == branch
    validate_ref(branch)


def test_a_missing_author_falls_back_to_the_head_owner() -> None:
    """Without an author the branch uses the head owner, and without both, ghost."""
    assert branch_name(10, "", "fix", "carol") == "pr/carol/pr-10-fix"
    assert branch_name(10, "", "fix", "") == "pr/ghost/pr-10-fix"
    assert (
        branch_name(10, "", "fix", "carol/app", prefix="mr") == "mr/carol-app/mr-10-fix"
    )


def test_worktree_ids_follow_provider_prefix() -> None:
    """Worktree IDs use pr-<N> on GitHub and mr-<N> on GitLab."""
    assert worktree_id(7, prefix="pr") == "pr-7"
    assert worktree_id(7, prefix="mr") == "mr-7"
    assert FORK.worktree_id == "pr-7"
    assert GITLAB_FORK.worktree_id == "mr-12"


def test_head_labels() -> None:
    """A fork's head label carries its owner; a same-repo head is the branch alone."""
    assert head_label("feature", "alice", from_fork=True) == "alice:feature"
    assert head_label("gh/bob/8/head", "o", from_fork=False) == "gh/bob/8/head"
    assert head_label("feature", "", from_fork=True) == ":feature"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("7", None),
        ("#7", GITHUB),
        ("pr-7", GITHUB),
        ("PR-7", GITHUB),
        ("pr-7-feature", GITHUB),
        ("pr/alice/pr-7-feature", GITHUB),
        ("!7", GITLAB),
        ("mr-7", GITLAB),
        ("MR-7", GITLAB),
        ("mr-7-fix", GITLAB),
        ("mr/bob/mr-7-fix", GITLAB),
        ("pr/alice/mr-7", None),
        ("https://github.com/o/r/pull/7", None),
        ("alice:feature", None),
    ],
)
def test_infer_provider_from_number_ref(text: str, expected: str | None) -> None:
    """Provider-qualified numbered refs hint their provider; bare numbers do not."""
    assert infer_provider_from_number_ref(text) == expected


def test_checkouts_round_trip_through_config_keys() -> None:
    """Recorded keys round-trip as checkouts, including nested GitLab URLs."""
    gh_branch = "pr/alice/pr-7-v1.2"
    gh_url = "https://github.com/o/r/pull/7"
    gl_branch = "mr/alice/mr-12-v1.2"
    gl_url = "https://gitlab.com/org/sub/app/-/merge_requests/12"
    pairs = dict(config_entries(gh_branch, gh_url, "alice:v1.2", "abc123"))
    pairs.update(config_entries(gl_branch, gl_url, "alice/app:v1.2", "def456"))
    pairs[git.branch_config_key(gl_branch, PROJECT_ID_KEY)] = "99"
    pairs["branch.half.git-wt-pr-head"] = "bob:x"
    pairs["branch.bad.git-wt-pr-url"] = "not a url"
    pairs["branch.bad.git-wt-pr-head"] = "bob:y"
    assert checkouts(pairs) == {
        gh_branch: ChangeRequestCheckout(
            gh_branch,
            ChangeRequestUrl(GITHUB, "github.com", "o/r", 7),
            "alice:v1.2",
            "abc123",
        ),
        gl_branch: ChangeRequestCheckout(
            gl_branch,
            ChangeRequestUrl(GITLAB, "gitlab.com", "org/sub/app", 12),
            "alice/app:v1.2",
            "def456",
            "99",
        ),
    }


@pytest.mark.parametrize(
    ("ref", "checkout", "expected"),
    [
        (ChangeRequestNumber(7), FORK, True),
        (ChangeRequestNumber(8), FORK, False),
        (ChangeRequestUrl(GITHUB, "github.com", "o/r", 7), FORK, True),
        (ChangeRequestUrl(GITHUB, "github.com", "o/other", 7), FORK, False),
        (ChangeRequestUrl(GITHUB, "ghe.example.com", "o/r", 7), FORK, False),
        (ChangeRequestHead("alice", "feature"), FORK, True),
        (ChangeRequestHead("ALICE", "feature"), FORK, True),
        (ChangeRequestHead("alice", "Feature"), FORK, False),
        (ChangeRequestHead("bob", "feature"), FORK, False),
        (ChangeRequestHead("ALICE/APP", "feature"), GITLAB_FORK, True),
        (ChangeRequestHead("alice", "feature"), GITLAB_FORK, True),
        (ChangeRequestHead("bob", "feature"), GITLAB_FORK, False),
        (ChangeRequestHead("alice/other", "feature"), GITLAB_FORK, False),
        (ChangeRequestUrl(GITLAB, "gitlab.com", "org/sub/app", 12), GITLAB_FORK, True),
    ],
)
def test_matches(
    ref: ChangeRequestRef,
    checkout: ChangeRequestCheckout,
    *,
    expected: bool,
) -> None:
    """Owners compare without case; branches and canonical URLs compare exactly."""
    assert ref.matches(checkout) is expected


def test_same_repo_heads_match_by_branch_alone() -> None:
    """A same-repo PR/MR is found by its head branch, a fork only with its owner."""
    assert SAME_REPO.has_same_repo_head("gh/bob/8/head")
    assert not FORK.has_same_repo_head("feature")
    assert not ChangeRequestHead("o", "gh/bob/8/head").matches(SAME_REPO)
