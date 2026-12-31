# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Repository hosting providers and provider resolution for a git-wt project."""

from git_wt.providers.base import (
    ChangeRequestCommits,
    ChangeRequestState,
    ChangeRequestStatus,
    ChangeRequestView,
    ChecksState,
    LookupResult,
    RemoteRepository,
    RepoProvider,
    ReviewDecision,
    find_change_request_containing_commit,
)
from git_wt.providers.resolution import (
    BY_NAME,
    GITHUB,
    GITLAB,
    PROVIDERS,
    detected_provider_names,
    provider_by_name,
    provider_terms_for_project,
    require_provider_enabled,
    resolve_optional_providers,
    resolve_required_providers,
    run_provider_with_fallback,
    try_provider_with_fallback,
)

__all__ = [
    "BY_NAME",
    "GITHUB",
    "GITLAB",
    "PROVIDERS",
    "ChangeRequestCommits",
    "ChangeRequestState",
    "ChangeRequestStatus",
    "ChangeRequestView",
    "ChecksState",
    "LookupResult",
    "RemoteRepository",
    "RepoProvider",
    "ReviewDecision",
    "detected_provider_names",
    "find_change_request_containing_commit",
    "provider_by_name",
    "provider_terms_for_project",
    "require_provider_enabled",
    "resolve_optional_providers",
    "resolve_required_providers",
    "run_provider_with_fallback",
    "try_provider_with_fallback",
]
