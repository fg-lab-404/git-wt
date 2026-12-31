# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Provider registry, repository auto-detection, and fallback execution."""

from collections.abc import Callable, Mapping, Sequence

from git_wt.change_requests import ChangeRequestUrl, ProviderTerms
from git_wt.config import DEFAULT_PROVIDER, PROVIDER_NONE, ProjectConfig
from git_wt.errors import GitWtError, UnsupportedRemoteError
from git_wt.external_clis import git
from git_wt.log import logger
from git_wt.project import Project
from git_wt.providers.base import RepoProvider
from git_wt.providers.github import GitHubProvider
from git_wt.providers.gitlab import GitLabProvider

GITHUB = GitHubProvider()
GITLAB = GitLabProvider()
PROVIDERS: tuple[RepoProvider, ...] = (GITHUB, GITLAB)
BY_NAME: Mapping[str, RepoProvider] = {
    provider.name: provider for provider in PROVIDERS
}

PROVIDER_CONFIG_REGEXP = r"^(remote\..+\.(gh-resolved|glab-resolved|url)|glab\..+)$"


def provider_by_name(name: str) -> RepoProvider | None:
    """Return the registered provider named ``name``, or ``None``."""
    return BY_NAME.get(name)


def require_provider_enabled(config: ProjectConfig) -> None:
    """Raise ``GitWtError`` when ``provider.type = "none"`` disables lookups."""
    if config.provider == PROVIDER_NONE:
        msg = (
            "repository provider lookups are disabled in git-wt.toml "
            "(provider.type = 'none')"
        )
        raise GitWtError(msg)


def _extract_remote_urls_from_git_config(pairs: Mapping[str, str]) -> dict[str, str]:
    """Extract ``remote -> url`` pairs from ``git config`` entries."""
    urls: dict[str, str] = {}
    for key, value in pairs.items():
        if key.startswith("remote.") and key.endswith(".url") and value:
            name = key.removeprefix("remote.").removesuffix(".url")
            if name:
                urls[name] = value
    return urls


def _providers_matching_remote_urls(
    urls: Mapping[str, str],
) -> tuple[RepoProvider, ...]:
    """Return providers matching the project's configured git remote URLs.

    When ``origin`` matches a single provider, prefer it over secondary mirrors.
    """
    # Unambiguous origin URL takes precedence over mirror remotes.
    origin_url = urls.get("origin")
    if origin_url is not None:
        origin_matches = tuple(
            provider
            for provider in PROVIDERS
            if provider.matches_remote_url(origin_url)
        )
        if len(origin_matches) == 1:
            return origin_matches
    # Fall back to scanning all remotes in config order.
    matched: list[RepoProvider] = []
    for url in urls.values():
        for provider in PROVIDERS:
            if provider.matches_remote_url(url) and provider not in matched:
                matched.append(provider)
    return tuple(matched)


def _detect_providers_from_repo_state(
    pairs: Mapping[str, str],
    urls: Mapping[str, str],
    *,
    ref_url: ChangeRequestUrl | None = None,
) -> tuple[RepoProvider, ...] | None:
    """Detect provider(s) from pre-fetched git config pairs, URLs, env, and ref URL."""
    # 1. CLI markers in git config (gh-resolved, glab-resolved, or glab.*).
    marker_matches = tuple(
        provider for provider in PROVIDERS if provider.matches_repo_config(pairs)
    )
    if len(marker_matches) == 1:
        return marker_matches
    # 2. Known host brands in remote URLs, narrowed by ref_url on mixed remotes.
    url_matches = _providers_matching_remote_urls(urls)
    if url_matches:
        if len(url_matches) > 1 and ref_url is not None:
            matched = BY_NAME.get(ref_url.provider)
            if matched is not None and matched in url_matches:
                return (matched,)
        return url_matches
    # 3. Provider host/repo environment variables (GH_HOST, GITLAB_HOST, etc.).
    env_matches = tuple(provider for provider in PROVIDERS if provider.matches_env())
    if len(env_matches) == 1:
        return env_matches
    # 4. Provider parsed from a full PR/MR URL argument on an opaque host.
    if ref_url is not None and ref_url.provider in BY_NAME:
        return (BY_NAME[ref_url.provider],)
    return None


def _select_configured_or_detected_providers(
    project: Project,
    config: ProjectConfig,
    *,
    ref_url: ChangeRequestUrl | None = None,
) -> tuple[RepoProvider, ...] | None:
    """Return deterministically selected provider(s), or ``None`` for opaque hosts.

    Returns an empty tuple when ``provider.type = "none"``.
    """
    # Lookups disabled in git-wt.toml.
    if config.provider == PROVIDER_NONE:
        return ()
    # Explicit provider configured in git-wt.toml.
    if config.provider != DEFAULT_PROVIDER:
        provider = BY_NAME.get(config.provider)
        return (provider,) if provider is not None else ()
    # Auto mode: inspect git config markers, remotes, env vars, and ref URL.
    pairs = git.config_key_value_pairs(project.main, PROVIDER_CONFIG_REGEXP)
    urls = _extract_remote_urls_from_git_config(pairs)
    return _detect_providers_from_repo_state(pairs, urls, ref_url=ref_url)


def detected_provider_names(
    project: Project,
    config: ProjectConfig,
) -> frozenset[str] | None:
    """Return deterministically configured or detected provider names, or ``None``.

    Returns ``None`` when ``provider.type = "auto"`` cannot identify the host
    locally (such as an opaque self-hosted remote). Returns an empty set when
    ``provider.type = "none"``.
    """
    selected = _select_configured_or_detected_providers(project, config)
    if selected is None:
        return None
    return frozenset(provider.name for provider in selected)


# Picks PR vs. MR wording for offline error messages without calling a provider.
def provider_terms_for_project(
    project: Project,
    config: ProjectConfig,
) -> ProviderTerms:
    """Return provider-native terms for ``project`` using only local state."""
    selected = _select_configured_or_detected_providers(project, config)
    # Single deterministic provider: use its terms even if its CLI is missing.
    if selected is not None and len(selected) == 1:
        return selected[0].terms
    # Opaque or multi-provider repo: use the sole installed CLI's terms if unique.
    if selected is None or len(selected) > 1:
        pool = PROVIDERS if selected is None else selected
        available = tuple(p for p in pool if p.is_available())
        if len(available) == 1:
            return available[0].terms
    return GITHUB.terms


def resolve_optional_providers(
    project: Project,
    config: ProjectConfig,
    *,
    ref_url: ChangeRequestUrl | None = None,
) -> tuple[RepoProvider, ...]:
    """Return installed candidate provider(s) for optional remote lookups.

    Returns an empty tuple when the project has no remotes, when ``provider.type``
    is ``"none"``, or when no matching provider's CLI is installed.
    """
    # Disabled in config: skip optional lookups.
    if config.provider == PROVIDER_NONE:
        return ()
    # Explicit provider: require both an installed CLI and at least one remote.
    if config.provider != DEFAULT_PROVIDER:
        provider = BY_NAME.get(config.provider)
        if (
            provider is not None
            and provider.is_available()
            and git.remotes(project.main)
        ):
            return (provider,)
        return ()
    # Auto mode: check installed CLIs before spawning git subprocesses.
    available = tuple(p for p in PROVIDERS if p.is_available())
    if not available:
        return ()
    pairs = git.config_key_value_pairs(project.main, PROVIDER_CONFIG_REGEXP)
    urls = _extract_remote_urls_from_git_config(pairs)
    if not urls and not git.remotes(project.main):
        return ()
    selected = _detect_providers_from_repo_state(pairs, urls, ref_url=ref_url)
    # Opaque host tries all installed CLIs; detected hosts keep installed matches.
    return (
        available
        if selected is None
        else tuple(provider for provider in selected if provider in available)
    )


def resolve_required_providers(
    project: Project,
    config: ProjectConfig,
    *,
    ref_url: ChangeRequestUrl | None = None,
) -> tuple[RepoProvider, ...]:
    """Return candidate provider(s) for an explicit change-request command.

    Raises ``GitWtError`` when ``provider.type = "none"`` or when no provider CLI
    is installed for an opaque or multi-provider host. When a single provider is
    known from config, remotes, or ``ref_url``, it is returned even if its CLI is
    missing so calling it produces that CLI's install hint.
    """
    require_provider_enabled(config)
    selected = _select_configured_or_detected_providers(
        project,
        config,
        ref_url=ref_url,
    )
    # Single known provider: return it so invoking it prints that CLI's install hint.
    if selected is not None and len(selected) <= 1:
        return selected
    # Opaque or multi-provider repo: restrict candidates to installed CLIs.
    pool = PROVIDERS if selected is None else selected
    available = tuple(provider for provider in pool if provider.is_available())
    if available:
        return available
    cli_names = " or ".join(provider.cli_name for provider in pool)
    msg = (
        f"no repository provider CLI is installed; install {cli_names} "
        "or set [provider] type in git-wt.toml"
    )
    raise GitWtError(msg)


def run_provider_with_fallback[T](
    candidates: Sequence[RepoProvider],
    action: Callable[[RepoProvider], T],
) -> tuple[RepoProvider, T]:
    """Run ``action`` across ``candidates``, advancing on ``UnsupportedRemoteError``.

    When every candidate raises ``UnsupportedRemoteError``, the last one is
    re-raised. Any other error stops immediately.
    """
    last_error: UnsupportedRemoteError | None = None
    for index, provider in enumerate(candidates):
        try:
            return provider, action(provider)
        except UnsupportedRemoteError as exc:
            last_error = exc
            if index + 1 < len(candidates):
                logger.info(
                    "%s does not recognize this repository (%s); trying %s",
                    provider.display_name,
                    exc,
                    candidates[index + 1].display_name,
                )
    if last_error is not None:
        raise last_error
    msg = "no repository provider configured for this project"
    raise UnsupportedRemoteError(msg)


def try_provider_with_fallback[T](
    candidates: Sequence[RepoProvider],
    action: Callable[[RepoProvider], T],
    *,
    on_error: Callable[[RepoProvider, GitWtError], None],
) -> tuple[RepoProvider, T] | None:
    """Run ``action`` across ``candidates`` for optional lookups.

    Returns ``None`` when every candidate raises ``UnsupportedRemoteError`` or
    ``candidates`` is empty. On any other ``GitWtError``, calls ``on_error`` with
    the failing provider and returns ``None``.
    """
    if not candidates:
        return None
    attempted = candidates[0]

    def call_and_record_attempted_provider(provider: RepoProvider) -> T:
        nonlocal attempted
        attempted = provider
        return action(provider)

    try:
        return run_provider_with_fallback(
            candidates,
            call_and_record_attempted_provider,
        )
    except UnsupportedRemoteError:
        return None
    except GitWtError as exc:
        on_error(attempted, exc)
        return None
