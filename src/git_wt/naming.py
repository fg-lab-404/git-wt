# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Branch naming: sanitization, the slash rule, template expansion, ref validation."""

import re
import string
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass

from git_wt import console
from git_wt.errors import GitWtError

RESERVED = frozenset({"HEAD", "FETCH_HEAD", "ORIG_HEAD", "MERGE_HEAD"})
FORBIDDEN_CHARS = frozenset(" ~^:?*[\\")

_IDENTITY_SOURCE = {
    "git_user_first_name": ("user.name", '"Your Name"'),
    "git_user_name": ("user.name", '"Your Name"'),
    "git_user_email_local": ("user.email", '"you@example.com"'),
}

VARIABLES = frozenset({"topic", *_IDENTITY_SOURCE})


def _lower(value: str) -> str:
    return unicodedata.normalize("NFC", value).lower()


def sanitize_component(value: str) -> str:
    """Lowercase; each run of non-letters/digits (any script) becomes ``-``."""
    return re.sub(r"[\W_]+", "-", _lower(value)).strip("-")


def sanitize_name(value: str) -> str:
    """Map a name without a slash to its sanitized form; dots stay.

    For example:

        Fix Login     -> fix-login
        v2.1 Notes    -> v2.1-notes
        __Fix__Login  -> fix-login
    """
    return re.sub(r"(?:[^\w.]|_)+", "-", _lower(value)).strip("-")


@dataclass(frozen=True)
class UserIdentity:
    """The template variables derived from the user's name and email."""

    git_user_first_name: str | None = None
    git_user_name: str | None = None
    git_user_email_local: str | None = None


SAMPLE_IDENTITY = UserIdentity("sample", "sample", "sample")


def parse_user_identity(
    user_name: str | None,
    user_email: str | None,
) -> UserIdentity:
    """Return the sanitized identity template variables for a name and email."""
    words = (user_name or "").split()
    first = sanitize_component(words[0]) if words else ""
    email_local = (user_email or "").split("@", 1)[0]
    return UserIdentity(
        git_user_first_name=first or None,
        git_user_name=sanitize_component(" ".join(words)) or None,
        git_user_email_local=sanitize_component(email_local) or None,
    )


def template_fields(template: str) -> list[str]:
    """Return the variables ``template`` references; reject unknown ones."""
    try:
        parsed = list(string.Formatter().parse(template))
    except ValueError as exc:
        msg = str(exc)
        raise GitWtError(msg) from exc
    fields: list[str] = []
    for _literal, field, spec, conversion in parsed:
        if field is None:
            continue
        if field not in VARIABLES:
            msg = f"unknown variable {{{field}}}"
            raise GitWtError(msg)
        if bool(spec or conversion):
            msg = f"format specifiers are not supported ({{{field}}})"
            raise GitWtError(msg)
        fields.append(field)
    return fields


def expand_template(
    template: str,
    topic: str,
    identity: UserIdentity,
) -> str:
    """Substitute ``topic`` and the ``identity`` variables into ``template``."""
    values: dict[str, str] = {"topic": topic}
    for field in template_fields(template):
        if field == "topic":
            continue
        value = getattr(identity, field)
        if value is None:
            key, example = _IDENTITY_SOURCE[field]
            msg = (
                f"naming template references {{{field}}}, "
                f"but git {key} is not set or has no usable characters.\n\n"
                f"  git config --global {key} {example}"
            )
            raise GitWtError(msg)
        values[field] = value
    return template.format(**values)


_REF_RULES: tuple[tuple[Callable[[str], bool], str], ...] = (
    (lambda ref: not ref, "empty"),
    (lambda ref: ref in RESERVED, "reserved name"),
    (lambda ref: ref == "@", "'@' alone is not allowed"),
    (lambda ref: ref.startswith("-"), "starts with '-'"),
    (lambda ref: ref.startswith("/") or ref.endswith("/"), "leading or trailing slash"),
    (lambda ref: "//" in ref, "empty path component"),
    (lambda ref: ".." in ref, "contains '..'"),
    (lambda ref: "@{" in ref, "contains '@{'"),
    (lambda ref: ref.endswith("."), "ends with '.'"),
    (lambda ref: any(_forbidden(ch) for ch in ref), "contains a forbidden character"),
    (
        lambda ref: any(c.startswith(".") for c in ref.split("/")),
        "a component starts with '.'",
    ),
    (
        lambda ref: any(c.endswith(".lock") for c in ref.split("/")),
        "a component ends with '.lock'",
    ),
)


def _forbidden(ch: str) -> bool:
    return ch in FORBIDDEN_CHARS or ch < " " or ch == "\x7f"


def _ref_problem(ref: str) -> str | None:
    """Return why ``ref`` is not a valid git branch name, or ``None`` when it is."""
    return next((problem for check, problem in _REF_RULES if check(ref)), None)


def is_valid_ref(ref: str) -> bool:
    """Return whether ``ref`` is a valid git branch name."""
    return _ref_problem(ref) is None


def validate_ref(ref: str) -> None:
    """Raise ``GitWtError`` unless ``ref`` is a valid git branch name."""
    problem = _ref_problem(ref)
    if problem is not None:
        msg = f"invalid branch name {ref!r}: {problem}"
        raise GitWtError(msg)


def has_slash(name: str) -> bool:
    """Map ``name`` to whether it contains a slash.

    In brackets, what ``git-wt add <name>`` does with it:

        alice/fix-login  -> True    (uses it as the branch as is)
        fix-login        -> False   (runs it through the template)
        Fix Login        -> False   (runs it through the template)
    """
    return "/" in name


def normalize(name: str) -> str:
    """Map user input ``name`` to the value the template receives.

    For example:

        Fix Login        -> fix-login         (no slash: sanitized)
        alice/fix-login  -> alice/fix-login   (slash: kept as is)
        !!!              -> error             (nothing usable)
        alice//x         -> error             (not a valid branch name)
    """
    if has_slash(name):
        validate_ref(name)
        return name
    normalized = sanitize_name(name)
    if not normalized:
        msg = "name contains no usable characters"
        raise GitWtError(msg)
    return normalized


def note_normalized(name: str, normalized: str) -> None:
    """Note on stderr when user input ``name`` was normalized to ``normalized``."""
    if normalized != name:
        console.note(f'name normalized to "{normalized}" (was "{name}")')


def resolve_branch(
    name: str,
    template: str,
    identity: UserIdentity,
) -> str:
    """Map ``name`` to its branch.

    Template ``u/{git_user_first_name}/{topic}``, first name ``alice``:

        Fix Login        -> u/alice/fix-login
        alice/fix-login  -> alice/fix-login
    """
    normalized = normalize(name)
    if has_slash(name):
        return name
    branch = expand_template(template, normalized, identity)
    validate_ref(branch)
    return branch


def validate_template(template: str) -> None:
    """Raise ``GitWtError`` when ``template`` cannot produce a valid branch name."""
    if "topic" not in template_fields(template):
        msg = "template must reference {topic}"
        raise GitWtError(msg)
    validate_ref(expand_template(template, "sample-name", SAMPLE_IDENTITY))


def names_for_branch(
    branch: str,
    template: str | None,
    identity: UserIdentity,
) -> tuple[str, ...]:
    """Map ``branch`` to every name ``git-wt add`` turns into it, shortest first.

    Template ``u/{git_user_first_name}/{topic}``, first name ``alice``:

        u/alice/fix-login  -> ("fix-login", "u/alice/fix-login")
        release/2.4        -> ("release/2.4",)
        main               -> ()   (no slash, and not the template's shape)

    Without a template: ``u/alice/fix-login -> ("u/alice/fix-login",)``.
    """
    names: list[str] = []
    topic = None if template is None else _topic_for_branch(branch, template, identity)
    if topic is not None:
        names.append(topic)
    if has_slash(branch) and _ref_problem(branch) is None:
        names.append(branch)
    return tuple(names)


def _topic_for_branch(
    branch: str,
    template: str,
    identity: UserIdentity,
) -> str | None:
    """Map ``branch`` to the topic ``git-wt add`` turns into it, or ``None``.

    Template ``u/{git_user_first_name}/{topic}``, first name ``alice``:

        u/alice/fix-login   -> fix-login
        u/alice/v2.1-notes  -> v2.1-notes
        u/alice/fix/login   -> None   (fix/login has a slash: add keeps it as is)
        u/alice/Fix-Login   -> None   (add Fix-Login makes u/alice/fix-login)
        u/bob/fix-login     -> None   (another user's prefix)
        feature/fix-login   -> None   (not the template's shape)

    Template ``{topic}-wip``: ``fix-login-wip -> fix-login``. Any branch maps to
    ``None`` when the template uses a name or email git config doesn't set.
    """
    marker = "\0"
    try:
        shape = expand_template(template, marker, identity)
    except GitWtError:
        return None
    prefix, _, suffix = shape.partition(marker)
    if marker in suffix:
        return None
    topic = branch[len(prefix) : len(branch) - len(suffix)]
    if has_slash(topic):
        return None
    try:
        resolved = resolve_branch(topic, template, identity)
    except GitWtError:
        return None
    return topic if resolved == branch and normalize(topic) == topic else None
