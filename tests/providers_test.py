# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for provider registry, remote detection, fallback, and guards."""

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt import providers
from git_wt.change_requests import GITHUB, GITLAB, ChangeRequestUrl
from git_wt.cli import cli
from git_wt.config import ProjectConfig
from git_wt.errors import ExitCode, GitWtError, UnsupportedRemoteError
from git_wt.project import Project
from git_wt.providers import GITHUB as GITHUB_PROVIDER
from git_wt.providers import GITLAB as GITLAB_PROVIDER
from git_wt.providers.base import extract_remote_host, host_matches_brand
from tests.conftest import (
    FORK_MR_BRANCH,
    FORK_PR_BRANCH,
    GH_NOT_ON_GITHUB,
    git,
    make_mr_worktree,
    make_pr_worktree,
    make_provider_config,
    make_worktree,
    publish_merge_request,
    publish_pull_request,
    write_config,
    write_script,
)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/org/app.git", "github.com"),
        ("http://gitlab.example.com:8080/g/p", "gitlab.example.com"),
        ("ssh://git@gitlab.corp.com:2222/g/s/p.git", "gitlab.corp.com"),
        ("git@github.com:org/app.git", "github.com"),
        ("git@gitlab.internal.org:org/sub/app.git", "gitlab.internal.org"),
        ("https://[bad/repo.git", None),
        ("/srv/origin.git", None),
        ("./origin.git", None),
        ("../origin.git", None),
        ("file:///srv/origin.git", None),
    ],
)
def test_extract_remote_host(url: str, expected: str | None) -> None:
    """Git remote URLs yield lowercase hosts; local paths yield None."""
    assert extract_remote_host(url) == expected


@pytest.mark.parametrize(
    ("host", "brand", "expected"),
    [
        ("github.com", GITHUB, True),
        ("github.corp.internal", GITHUB, True),
        ("corp.github.net", GITHUB, True),
        ("gitlab.com", GITLAB, True),
        ("gitlab.company.org", GITLAB, True),
        ("mygitlab.com", GITLAB, False),
        ("git.corp.internal", GITHUB, False),
        ("git.corp.internal", GITLAB, False),
    ],
)
def test_host_matches_brand(host: str, brand: str, *, expected: bool) -> None:
    """Brand matching checks dot-separated host labels, not arbitrary substrings."""
    assert host_matches_brand(host, brand) is expected


def test_explicit_provider_config_overrides_remote_url(project: Project) -> None:
    """An explicit ``[provider] type`` overrides remote URL auto-detection."""
    git(project.main, "remote", "set-url", "origin", "git@github.com:o/r.git")
    assert providers.resolve_required_providers(
        project,
        ProjectConfig(provider=GITLAB),
    ) == (GITLAB_PROVIDER,)
    assert (
        providers.resolve_optional_providers(
            project,
            ProjectConfig(provider="none"),
        )
        == ()
    )
    with pytest.raises(GitWtError, match=r"disabled in git-wt\.toml"):
        providers.resolve_required_providers(project, ProjectConfig(provider="none"))


@pytest.mark.parametrize(
    ("remote_url", "expected"),
    [
        ("git@github.com:org/app.git", GITHUB_PROVIDER),
        ("https://github.corp.com/org/app.git", GITHUB_PROVIDER),
        ("git@gitlab.com:org/team/app.git", GITLAB_PROVIDER),
        ("https://gitlab.company.org/org/app.git", GITLAB_PROVIDER),
    ],
)
def test_auto_detects_provider_from_remote_url(
    project: Project,
    remote_url: str,
    expected: providers.RepoProvider,
) -> None:
    """``provider.type = "auto"`` detects GitHub and GitLab from origin's URL."""
    git(project.main, "remote", "set-url", "origin", remote_url)
    assert providers.resolve_required_providers(project, ProjectConfig()) == (expected,)
    assert providers.resolve_optional_providers(project, ProjectConfig()) == (expected,)


def test_auto_prefers_origin_when_secondary_mirror_uses_other_provider(
    project: Project,
) -> None:
    """When origin is GitLab and a mirror remote is GitHub, origin wins."""
    git(project.main, "remote", "set-url", "origin", "git@gitlab.com:g/p.git")
    git(project.main, "remote", "add", "mirror", "git@github.com:g/p.git")
    assert providers.resolve_required_providers(project, ProjectConfig()) == (
        GITLAB_PROVIDER,
    )


def test_auto_detects_provider_from_git_config_markers(project: Project) -> None:
    """Repo markers ``gh-resolved`` and ``glab-resolved`` select the provider."""
    git(project.main, "remote", "set-url", "origin", "git@code.corp.internal:o/r.git")
    git(project.main, "config", "remote.origin.glab-resolved", "base")
    assert providers.resolve_required_providers(project, ProjectConfig()) == (
        GITLAB_PROVIDER,
    )
    git(project.main, "config", "--unset", "remote.origin.glab-resolved")
    git(project.main, "config", "remote.origin.gh-resolved", "base")
    assert providers.resolve_required_providers(project, ProjectConfig()) == (
        GITHUB_PROVIDER,
    )


def test_auto_detects_provider_from_env_vars(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Provider host env vars disambiguate opaque self-hosted remotes."""
    git(project.main, "remote", "set-url", "origin", "git@code.corp.internal:o/r.git")
    monkeypatch.setenv("GITLAB_HOST", "code.corp.internal")
    assert providers.resolve_required_providers(project, ProjectConfig()) == (
        GITLAB_PROVIDER,
    )


def test_auto_uses_ref_url_on_opaque_remote(project: Project) -> None:
    """A full PR/MR URL disambiguates an opaque self-hosted remote."""
    git(project.main, "remote", "set-url", "origin", "git@code.corp.internal:o/r.git")
    mr_url = ChangeRequestUrl(GITLAB, "code.corp.internal", "org/app", 9)
    assert providers.resolve_required_providers(
        project,
        ProjectConfig(),
        ref_url=mr_url,
    ) == (GITLAB_PROVIDER,)


@pytest.mark.usefixtures("gh_missing")
def test_opaque_remote_uses_single_installed_cli(project: Project) -> None:
    """When only glab is installed on an opaque host, only glab is returned."""
    git(project.main, "remote", "set-url", "origin", "git@code.corp.internal:o/r.git")
    assert providers.resolve_required_providers(project, ProjectConfig()) == (
        GITLAB_PROVIDER,
    )
    assert providers.resolve_optional_providers(project, ProjectConfig()) == (
        GITLAB_PROVIDER,
    )


@pytest.mark.usefixtures("providers_missing")
def test_opaque_remote_with_no_cli_installed(project: Project) -> None:
    """With no provider CLI on PATH, optional is empty and required explains why."""
    git(project.main, "remote", "set-url", "origin", "git@code.corp.internal:o/r.git")
    assert providers.resolve_optional_providers(project, ProjectConfig()) == ()
    with pytest.raises(GitWtError, match=r"no repository provider CLI is installed"):
        providers.resolve_required_providers(project, ProjectConfig())


def test_run_provider_with_fallback_advances_on_unsupported_remote_only(
    project: Project,
    origin: Path,
    runner: CliRunner,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When gh reports a non-GitHub remote, opaque auto-mode falls through to glab."""
    monkeypatch.chdir(project.main)
    write_script(bin_dir / "gh", f"echo '{GH_NOT_ON_GITHUB}' >&2\nexit 1")
    branch_payload = json.dumps(
        {
            "data": {
                "project": {
                    "b0": {
                        "nodes": [
                            {
                                "iid": "5",
                                "webUrl": "https://gitlab.com/org/team/app/-/merge_requests/5",
                                "state": "opened",
                                "draft": False,
                                "approved": True,
                                "detailedMergeStatus": "MERGEABLE",
                                "headPipeline": {"status": "SUCCESS"},
                                "reviewers": {"nodes": []},
                            },
                        ],
                    },
                },
            },
        },
    )
    checkout_payload = json.dumps(
        {
            "data": {
                "project": {
                    "n0": {
                        "iid": "12",
                        "webUrl": "https://gitlab.com/org/team/app/-/merge_requests/12",
                        "state": "opened",
                        "draft": False,
                        "approved": True,
                        "detailedMergeStatus": "MERGEABLE",
                        "headPipeline": {"status": "SUCCESS"},
                        "reviewers": {"nodes": []},
                    },
                },
            },
        },
    )
    write_script(
        bin_dir / "glab",
        f"""if [ "$1 $2" = "repo view" ]; then
    echo '{{"id": 4242, "path_with_namespace": "org/team/app", "web_url": "https://gitlab.com/org/team/app"}}'
    exit 0
fi
case "$*" in
    *"n0="*)
        cat <<'JSON'
{checkout_payload}
JSON
        ;;
    *)
        cat <<'JSON'
{branch_payload}
JSON
        ;;
esac
""",
    )
    publish_merge_request(origin, 12, {"mr.txt": "mr\n"})
    make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    make_worktree(project, "u/test/feat")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert "!5 open ✓ approved" in result.stdout
    assert "!12 open ✓ approved" in result.stdout
    assert result.stderr == ""


def test_run_provider_with_fallback_stops_on_non_unsupported_error() -> None:
    """Auth or network errors stop fallback immediately instead of hiding them."""
    seen: list[str] = []

    def fail_auth(provider: providers.RepoProvider) -> None:
        seen.append(provider.name)
        msg = "bad token"
        raise GitWtError(msg)

    with pytest.raises(GitWtError, match="bad token"):
        providers.run_provider_with_fallback(
            (GITHUB_PROVIDER, GITLAB_PROVIDER),
            fail_auth,
        )
    assert seen == [GITHUB]

    seen.clear()

    def unsupported_all(provider: providers.RepoProvider) -> None:
        seen.append(provider.name)
        msg = f"not on {provider.name}"
        raise UnsupportedRemoteError(msg)

    with pytest.raises(UnsupportedRemoteError, match="not on gitlab"):
        providers.run_provider_with_fallback(
            (GITHUB_PROVIDER, GITLAB_PROVIDER),
            unsupported_all,
        )
    assert seen == [GITHUB, GITLAB]


def test_cross_provider_url_is_refused_before_cli_call(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Passing a GitHub URL in a GitLab project fails without calling glab."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config(GITLAB))
    result = runner.invoke(
        cli,
        ["add", "--remote", "https://github.com/o/r/pull/7"],
    )
    assert result.exit_code == ExitCode.FAILURE
    assert "github.com/o/r is not this project's repository on GitLab" in result.output


def test_provider_none_disables_list_and_blocks_add_remote_pr(
    project: Project,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``provider.type = "none"`` skips remote lookups and blocks PR checkout/pull."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config("none"))
    make_worktree(project, "u/test/feat")
    listed = runner.invoke(cli, ["list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    assert listed.stdout.splitlines() == ["feat    u/test/feat    clean"]
    assert listed.stderr == ""
    added = runner.invoke(cli, ["add", "--remote", "7"])
    assert added.exit_code == ExitCode.FAILURE
    assert "disabled in git-wt.toml" in added.output
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    pulled = runner.invoke(cli, ["pull", "pr-7"])
    assert pulled.exit_code == ExitCode.FAILURE
    assert "disabled in git-wt.toml" in pulled.output


@pytest.mark.usefixtures("gh_missing")
def test_provider_terms_for_project_follows_single_installed_cli_on_opaque_remote(
    project: Project,
) -> None:
    """On an opaque host with only glab installed, local errors use merge request."""
    git(project.main, "remote", "set-url", "origin", "git@code.corp.internal:g/p.git")
    assert providers.provider_terms_for_project(project, ProjectConfig()) == (
        GITLAB_PROVIDER.terms
    )


def test_multi_remote_mixed_providers_narrow_by_ref_url(project: Project) -> None:
    """When remotes span GitHub and GitLab without origin, ref_url picks the match."""
    git(project.main, "remote", "set-url", "origin", "git@code.corp.internal:g/p.git")
    git(project.main, "remote", "add", "gh-mirror", "git@github.com:o/r.git")
    git(project.main, "remote", "add", "gl-upstream", "git@gitlab.com:g/p.git")
    mr_url = ChangeRequestUrl(GITLAB, "gitlab.com", "g/p", 12)
    assert providers.resolve_required_providers(
        project,
        ProjectConfig(),
        ref_url=mr_url,
    ) == (GITLAB_PROVIDER,)


def test_fallback_warning_uses_failing_providers_terms(
    project: Project,
    origin: Path,
    runner: CliRunner,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After gh falls through on UnsupportedRemoteError, glab error warns as MR."""
    del origin
    monkeypatch.chdir(project.main)
    write_script(bin_dir / "gh", f"echo '{GH_NOT_ON_GITHUB}' >&2\nexit 1")
    write_script(bin_dir / "glab", "echo 'ERROR: No token provided' >&2\nexit 1")
    path = make_worktree(project, "u/test/feat")
    (path / "work.txt").write_text("work\n")
    git(path, "add", "work.txt")
    git(path, "commit", "-q", "-m", "work")
    removed = runner.invoke(cli, ["remove", "feat"])
    assert removed.exit_code == ExitCode.FAILURE
    assert "merged merge requests not checked for 'u/test/feat'" in removed.output
    assert "glab auth login" in removed.output


@pytest.mark.usefixtures("gh_missing")
def test_mixed_remotes_filter_to_installed_cli_for_required_and_terms(
    project: Project,
) -> None:
    """With both GitHub and GitLab remotes and only glab installed, use glab."""
    git(project.main, "remote", "set-url", "origin", "git@code.corp.internal:g/p.git")
    git(project.main, "remote", "add", "gh-mirror", "git@github.com:o/r.git")
    git(project.main, "remote", "add", "gl-upstream", "git@gitlab.com:g/p.git")
    assert providers.resolve_required_providers(project, ProjectConfig()) == (
        GITLAB_PROVIDER,
    )
    assert providers.provider_terms_for_project(project, ProjectConfig()) == (
        GITLAB_PROVIDER.terms
    )


@pytest.mark.usefixtures("providers_missing")
def test_mixed_remotes_without_any_cli_report_both_options(project: Project) -> None:
    """With mixed remotes and neither CLI installed, report missing CLIs clearly."""
    git(project.main, "remote", "set-url", "origin", "git@code.corp.internal:g/p.git")
    git(project.main, "remote", "add", "gh-mirror", "git@github.com:o/r.git")
    git(project.main, "remote", "add", "gl-upstream", "git@gitlab.com:g/p.git")
    assert providers.resolve_optional_providers(project, ProjectConfig()) == ()
    with pytest.raises(GitWtError, match="no repository provider CLI is installed"):
        providers.resolve_required_providers(project, ProjectConfig())


@pytest.mark.usefixtures("glab_missing")
def test_auto_mode_missing_detected_cli_stays_quiet_when_other_cli_exists(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GitLab remote with glab missing and gh installed skips list quietly."""
    monkeypatch.chdir(project.main)
    git(project.main, "remote", "set-url", "origin", "git@gitlab.com:org/app.git")
    assert providers.resolve_optional_providers(project, ProjectConfig()) == ()
    assert providers.resolve_required_providers(project, ProjectConfig()) == (
        GITLAB_PROVIDER,
    )
    assert (
        providers.resolve_optional_providers(project, ProjectConfig(provider=GITLAB))
        == ()
    )
    make_worktree(project, "u/test/feat")
    listed = runner.invoke(cli, ["list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    assert listed.stdout.splitlines() == ["feat    u/test/feat    clean"]
    assert listed.stderr == ""


def test_explicit_provider_mismatch_blocks_pull_and_skips_wrong_provider_on_remove(
    project: Project,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A GitHub PR checkout under provider.type=gitlab fails pull and skips glab."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config(GITLAB))
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    path = make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    pulled = runner.invoke(cli, ["pull", "pr-7"])
    assert pulled.exit_code == ExitCode.FAILURE
    assert "provider.type is 'gitlab'" in pulled.output
    (path / "extra.txt").write_text("extra\n")
    git(path, "add", "extra.txt")
    git(path, "commit", "-q", "-m", "extra")
    removed = runner.invoke(cli, ["remove", "pr-7"])
    assert removed.exit_code == ExitCode.FAILURE
    assert "merge requests not checked" not in removed.output
    assert "pull requests not checked" not in removed.output
    assert "not in pull request #7 or on any remote" in removed.output
