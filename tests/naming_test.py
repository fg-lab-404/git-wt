# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for branch naming: sanitization, slash rule, templates, ref validation."""

import pytest

from git_wt import naming
from git_wt.errors import GitWtError
from git_wt.naming import UserIdentity

TEMPLATE = "u/{git_user_first_name}/{topic}"
JANE = naming.parse_user_identity("Jane Müller", "jane.m@example.com")


def test_parse_user_identity_is_sanitized() -> None:
    """Every identity variable is lowercased and dashed."""
    assert (
        UserIdentity(
            git_user_first_name="jane",
            git_user_name="jane-müller",
            git_user_email_local="jane-m",
        )
        == JANE
    )


def test_parse_user_identity_first_word_keeps_punctuation_collapsed() -> None:
    """Parenthesised nicknames collapse into dashes."""
    identity = naming.parse_user_identity("Jane(Janie) Müller", None)
    assert identity.git_user_first_name == "jane-janie"
    assert identity.git_user_email_local is None


def test_parse_user_identity_unset() -> None:
    """Missing identity yields ``None`` for every variable."""
    assert naming.parse_user_identity(None, None) == UserIdentity()


@pytest.mark.parametrize(
    ("raw", "normalized"),
    [
        ("auth-refactor", "auth-refactor"),
        ("Auth Refactor", "auth-refactor"),
        ("  weird__Name!! ", "weird-name"),
        ("v1.2", "v1.2"),
    ],
)
def test_resolve_branch_sanitizes_names_without_a_slash(
    raw: str,
    normalized: str,
) -> None:
    """Names without a slash are sanitized before the template applies."""
    assert naming.normalize(raw) == normalized
    assert naming.resolve_branch(raw, TEMPLATE, JANE) == f"u/jane/{normalized}"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("auth-refactor", "u/jane/auth-refactor"),
        ("main", "u/jane/main"),
        ("release/2.4.0", "release/2.4.0"),
        ("feat/PaymentAPI", "feat/PaymentAPI"),
        ("u/alice/thing", "u/alice/thing"),
        ("u/jane/auth-refactor", "u/jane/auth-refactor"),
    ],
)
def test_resolve_branch_slash_rule(name: str, expected: str) -> None:
    """Names without a slash go through the template; slashed names stay verbatim."""
    assert naming.resolve_branch(name, TEMPLATE, JANE) == expected


def test_resolve_branch_other_variables() -> None:
    """Every documented variable expands."""
    template = "{git_user_email_local}/{git_user_name}/{topic}"
    assert naming.resolve_branch("x", template, JANE) == "jane-m/jane-müller/x"


def test_resolve_branch_missing_identity() -> None:
    """An unset git identity fails loudly with the fix."""
    unset = naming.parse_user_identity(None, None)
    with pytest.raises(GitWtError, match=r"git user.name is not set") as info:
        naming.resolve_branch("x", TEMPLATE, unset)
    assert 'git config --global user.name "Your Name"' in str(info.value)


def test_resolve_branch_empty_name() -> None:
    """A name that sanitizes to nothing is rejected."""
    with pytest.raises(GitWtError, match="no usable characters"):
        naming.resolve_branch("!!!", TEMPLATE, JANE)


@pytest.mark.parametrize(
    "ref",
    [
        "a//b",
        "feat/.hidden",
        "x..y",
        "a/b/",
        "/a",
        "HEAD",
        "foo.lock",
        "bad@{ref}",
        "has space",
        "ends.",
        "-dash",
        "ctrl\x01char",
        "star*",
    ],
)
def test_validate_ref_rejects(ref: str) -> None:
    """Names git would refuse are rejected up front."""
    with pytest.raises(GitWtError, match="invalid branch name"):
        naming.validate_ref(ref)


def test_resolve_branch_validates_slashed_names() -> None:
    """Slashed names skip the template but not validation."""
    with pytest.raises(GitWtError, match="empty path component"):
        naming.resolve_branch("a//b", TEMPLATE, JANE)


def test_validate_template_accepts() -> None:
    """Valid templates pass without raising."""
    naming.validate_template(TEMPLATE)
    naming.validate_template("{topic}")


@pytest.mark.parametrize(
    ("template", "problem"),
    [
        ("{nope}/{topic}", "unknown variable"),
        ("{git_user_name}", "must reference"),
        ("x/{topic:>3}", "format specifiers"),
        ("{topic", "expected"),
        ("{topic}.", "invalid branch name"),
        ("HEAD", "must reference"),
    ],
)
def test_validate_template_rejects(template: str, problem: str) -> None:
    """Broken templates fail at validation time, before any worktree is created."""
    with pytest.raises(GitWtError, match=problem):
        naming.validate_template(template)


def test_names_keep_letters_from_any_script() -> None:
    """A user.name without Latin letters still yields template variables."""
    identity = naming.parse_user_identity("张伟", "zw@example.com")
    assert identity.git_user_first_name == "张伟"
    assert naming.resolve_branch("修复 登录", TEMPLATE, identity) == "u/张伟/修复-登录"


TEST_USER = naming.parse_user_identity("Test User", "test@example.com")


@pytest.mark.parametrize(
    ("branch", "template", "names"),
    [
        ("u/test/feat", TEMPLATE, ("feat", "u/test/feat")),
        ("u/test/v1.2", TEMPLATE, ("v1.2", "u/test/v1.2")),
        ("u/alice/x", TEMPLATE, ("u/alice/x",)),
        ("u/test/Caps", TEMPLATE, ("u/test/Caps",)),
        ("u/test/a/b", TEMPLATE, ("u/test/a/b",)),
        ("develop", TEMPLATE, ()),
        ("main", "{topic}", ("main",)),
        ("release/2.4", "{topic}", ("release/2.4",)),
        ("a/a", "{topic}/{topic}", ("a/a",)),
        ("u/test/feat", None, ("u/test/feat",)),
        ("develop", None, ()),
    ],
)
def test_names_for_branch(
    branch: str,
    template: str | None,
    names: tuple[str, ...],
) -> None:
    """Every name offered for a branch resolves back to it; the topic is first."""
    assert naming.names_for_branch(branch, template, TEST_USER) == names
    for name in names:
        assert naming.resolve_branch(name, template or TEMPLATE, TEST_USER) == branch


def test_names_for_branch_without_identity() -> None:
    """A template that needs an unset identity offers the full branch only."""
    identity = naming.parse_user_identity(None, None)
    assert naming.names_for_branch("u/test/feat", TEMPLATE, identity) == (
        "u/test/feat",
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Auth Refactor", "auth-refactor"),
        ("release/2.4.0", "release/2.4.0"),
        ("𠀀x", "𠀀x"),
    ],
)
def test_normalize(name: str, expected: str) -> None:
    """Sanitize names without a slash, keep the rest; a second pass changes nothing."""
    assert naming.normalize(name) == expected
    assert naming.normalize(expected) == expected


@pytest.mark.parametrize(
    ("name", "problem"),
    [("!!!", "no usable characters"), ("a//b", "empty path component")],
)
def test_normalize_rejects(name: str, problem: str) -> None:
    """A name with nothing usable, or an invalid name with a slash, is refused."""
    with pytest.raises(GitWtError, match=problem):
        naming.normalize(name)
