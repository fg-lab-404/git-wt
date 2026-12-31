# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Unit and end-to-end CLI tests for ``GitLabProvider`` against scripted ``glab``."""

import json
import logging
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from typing import NoReturn

import pytest
from click.testing import CliRunner

from git_wt import change_requests, console, proc, worktree
from git_wt.change_requests import ChangeRequestHead, ChangeRequestNumber
from git_wt.cli import cli
from git_wt.errors import ExitCode, GitWtError, UnsupportedRemoteError
from git_wt.proc import ProcessResult
from git_wt.project import Project
from git_wt.providers import (
    ChangeRequestCommits,
    ChangeRequestState,
    ChangeRequestView,
    ChecksState,
    LookupResult,
    ReviewDecision,
    gitlab,
)
from git_wt.shell import CD_FILE_ENV
from tests.conftest import (
    FORK_MR_BRANCH,
    FORK_PR_BRANCH,
    GH_NOT_ON_GITHUB,
    GITLAB_PROJECT_ID,
    GITLAB_PROJECT_PATH,
    GLAB_NOT_ON_GITLAB,
    SAME_REPO_MR_BRANCH,
    SUBMODULE,
    SubmoduleRepo,
    branch_of,
    commit_files,
    git,
    local_branches,
    make_config,
    make_mr_worktree,
    make_pr_worktree,
    make_provider_config,
    make_worktree,
    publish_merge_request,
    publish_pull_request,
    same_path,
    upstream_of,
    write_config,
    write_files,
    write_script,
)

REPO_HOST = "gitlab.example.com"
REPO_PATH = GITLAB_PROJECT_PATH
SLOW_GLAB_SECONDS = 5
REPO_VIEW = json.dumps(
    {
        "id": int(GITLAB_PROJECT_ID),
        "path_with_namespace": REPO_PATH,
        "web_url": f"https://{REPO_HOST}/{REPO_PATH}",
    },
)
PROVIDER = gitlab.GitLabProvider()
MR_URL = f"https://{REPO_HOST}/{REPO_PATH}/-/merge_requests/42"

# Scripted glab serving MR 12 (fork alice/app:feature) and MR 13 (same-repo fix/login)
# on project org/team/app (id 4242), plus batched GraphQL status/commit queries.
FAKE_MR_GLAB = f"""\
[ -n "${{FAKE_GLAB_LOG:-}}" ] && printf '%s %s\\n' "$PWD" "$*" >> "$FAKE_GLAB_LOG"
path="${{FAKE_GLAB_REPO_PATH:-{GITLAB_PROJECT_PATH}}}"
pid="${{FAKE_GLAB_REPO_ID:-{GITLAB_PROJECT_ID}}}"
base="https://gitlab.com/$path"

mr_view_json() {{
    printf '{{"iid": "%s", "webUrl": "%s/-/merge_requests/%s", ' "$1" "$base" "$1"
    printf '"sourceBranch": "%s", "author": {{"username": "%s"}}, ' "$2" "$3"
    printf '"sourceProject": {{"fullPath": "%s"}}, ' "$4"
    printf '"targetProject": {{"fullPath": "%s"}}}}' "$path"
}}

mr_status_json() {{
    printf '{{"iid": "%s", "webUrl": "%s/-/merge_requests/%s", ' "$1" "$base" "$1"
    printf '"state": "%s", "draft": %s, "approved": %s, ' "$2" "$3" "$4"
    printf '"detailedMergeStatus": "%s", "headPipeline": %s, ' "$5" "$6"
    printf '"reviewers": {{"nodes": []}}}}'
}}

case "$1 $2" in
    "repo view")
        printf '{{"id": %s, "path_with_namespace": "%s", ' "$pid" "$path"
        printf '"web_url": "%s"}}\\n' "$base"
        ;;
    "mr checkout")
        [ "$4" = --branch ] || {{ echo "unexpected glab call: $*" >&2; exit 2; }}
        if [ -n "${{FAKE_GLAB_CHECKOUT_FAILS:-}}" ]; then
            echo "glab: checkout failed" >&2
            exit 1
        fi
        if [ "${{6:-}}" = --force ]; then
            if ! git diff --quiet || ! git diff --cached --quiet; then
                echo "error: working tree has uncommitted changes" >&2
                exit 1
            fi
            git fetch -q origin "refs/merge-requests/$3/head" &&
                git reset -q --hard FETCH_HEAD
            exit
        fi
        case "$3" in
            12)
                git fetch -q origin "refs/merge-requests/12/head:$5" &&
                    git checkout -q "$5"
                ;;
            13)
                ref="+refs/heads/fix/login:refs/remotes/origin/fix/login"
                git fetch -q origin "$ref" &&
                    git checkout -q -b "$5" --track "origin/fix/login"
                ;;
            *) exit 1 ;;
        esac || exit 1
        ;;
    "api graphql")
        iid=""
        branch_lookup=""
        for arg in "$@"; do
            case "$arg" in
                iid=*) iid="${{arg#iid=}}" ;;
                branch=*) branch_lookup="${{arg#branch=}}" ;;
            esac
        done
        gid="gid://gitlab/Project/$pid"
        if [ -n "$iid" ]; then
            printf '{{"data": {{"project": {{"id": "%s", "mergeRequest": ' "$gid"
            case "$iid" in
                12) mr_view_json 12 feature alice alice/app ;;
                13) mr_view_json 13 fix/login bob "$path" ;;
                *) printf 'null' ;;
            esac
            printf '}}}}}}\\n'
            exit 0
        fi
        if [ -n "$branch_lookup" ]; then
            printf '{{"data": {{"project": {{"id": "%s", ' "$gid"
            printf '"mergeRequests": {{"nodes": ['
            if [ "$branch_lookup" = "feature" ]; then
                mr_view_json 12 feature alice alice/app
            fi
            printf ']}}}}}}}}\\n'
            exit 0
        fi
        printf '{{"data": {{"project": {{'
        sep=""
        while [ $# -gt 0 ]; do
            case "$1=${{2:-}}" in
                -f=n[0-9]*=*)
                    alias="${{2%%=*}}"
                    num="${{2#*=}}"
                    ref="refs/merge-requests/$num/head"
                    oid=$(git ls-remote origin "$ref" | cut -f1)
                    state="${{FAKE_GLAB_STATE:-opened}}"
                    printf '%s"%s": {{"iid": "%s", ' "$sep" "$alias" "$num"
                    printf '"webUrl": "%s/-/merge_requests/%s", ' "$base" "$num"
                    printf '"state": "%s", "draft": false, ' "$state"
                    printf '"approved": true, "detailedMergeStatus": "MERGEABLE", '
                    printf '"headPipeline": {{"status": "SUCCESS"}}, '
                    printf '"reviewers": {{"nodes": []}}, '
                    printf '"diffHeadSha": "%s", "commits": {{"nodes": [' "$oid"
                    csep=""
                    for commit in ${{FAKE_GLAB_COMMITS:-$oid}}; do
                        printf '%s{{"sha": "%s"}}' "$csep" "$commit"
                        csep=","
                    done
                    printf ']}}}}'
                    sep=","
                    ;;
                -f=b[0-9]*=*)
                    alias="${{2%%=*}}"
                    br="${{2#*=}}"
                    printf '%s"%s": {{"nodes": [' "$sep" "$alias"
                    case "$br" in
                        */merged)
                            oid="${{FAKE_GLAB_OID:-$(git rev-parse "refs/heads/$br")}}"
                            printf '{{"iid": "42", '
                            printf '"webUrl": "%s/-/merge_requests/42", ' "$base"
                            printf '"state": "merged", "draft": false, '
                            printf '"approved": true, '
                            printf '"detailedMergeStatus": "MERGEABLE", '
                            printf '"headPipeline": {{"status": "FAILED"}}, '
                            printf '"reviewers": {{"nodes": []}}, '
                            printf '"diffHeadSha": "%s", ' "$oid"
                            printf '"commits": {{"nodes": [{{"sha": "%s"}}]}} }}' "$oid"
                            ;;
                        */open)
                            mr_status_json 41 opened false true MERGEABLE \
                                '{{"status": "SUCCESS"}}'
                            ;;
                        */draft)
                            mr_status_json 43 opened true false DRAFT_STATUS \
                                '{{"status": "RUNNING"}}'
                            ;;
                        */changes)
                            mr_status_json 44 opened false false REQUESTED_CHANGES \
                                '{{"status": "FAILED"}}'
                            ;;
                        */closed)
                            mr_status_json 45 closed false false NOT_OPEN null
                            ;;
                    esac
                    printf ']}}'
                    sep=","
                    ;;
            esac
            shift
        done
        printf '}}}}}}\\n'
        ;;
    *) echo "unexpected glab call: $*" >&2; exit 1 ;;
esac
"""


def script_glab(
    bin_dir: Path,
    output: str,
    exit_code: int = 0,
    repo_view: str = REPO_VIEW,
) -> Path:
    """Script ``glab`` in ``bin_dir``; return the file its GraphQL args go to."""
    log = bin_dir.parent / "glab-args"
    write_script(
        bin_dir / "glab",
        f"""if [ "$1 $2" = "repo view" ]; then
    cat <<'JSON'
{repo_view}
JSON
    exit 0
fi
printf '%s\\n' "$@" > "{log}"
cat <<'JSON'
{output}
JSON
exit {exit_code}""",
    )
    return log


def graphql_query(log: Path) -> str:
    """Return the GraphQL query string passed to the scripted ``glab``."""
    args = log.read_text().splitlines()
    return next(arg for arg in args if arg.startswith("query="))


def mr_status_node(
    iid: str,
    pipeline: str | None = None,
    **fields: object,
) -> dict[str, object]:
    """Return one GitLab GraphQL ``MergeRequest`` status node."""
    node: dict[str, object] = {
        "iid": iid,
        "headPipeline": None if pipeline is None else {"status": pipeline},
        "reviewers": {"nodes": []},
    }
    node.update(fields)
    return node


def script_graphql(bin_dir: Path, lookups: dict[str, list[dict[str, object]]]) -> None:
    """Make ``glab`` answer batched branch queries with ``lookups``."""
    project_data = {alias: {"nodes": nodes} for alias, nodes in lookups.items()}
    script_glab(bin_dir, json.dumps({"data": {"project": project_data}}))


@pytest.fixture
def mr_glab(
    project: Project,
    bin_dir: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    """Configure ``project`` for GitLab and install ``FAKE_MR_GLAB`` on PATH."""
    write_config(project, make_provider_config("gitlab"))
    write_script(bin_dir / "glab", FAKE_MR_GLAB)
    log = tmp_path / "glab-calls"
    monkeypatch.setenv("FAKE_GLAB_LOG", str(log))
    monkeypatch.chdir(project.main)
    return log


# ---------------------------------------------------------------------------
# Unit tests for GitLabProvider
# ---------------------------------------------------------------------------


def test_is_available() -> None:
    """A glab on PATH counts as available."""
    assert PROVIDER.is_available()


@pytest.mark.usefixtures("glab_missing")
def test_not_available() -> None:
    """Without glab on PATH, it counts as missing."""
    assert not PROVIDER.is_available()


def test_glab_env_disables_updates_and_prompts(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """Every glab call receives GLAB_CHECK_UPDATE=false and GLAB_NO_PROMPT=true."""
    env_log = tmp_path / "glab-env"
    write_script(
        bin_dir / "glab",
        f'printf "%s %s\\n" "$GLAB_CHECK_UPDATE" "$GLAB_NO_PROMPT" > "{env_log}"\n'
        f"echo '{REPO_VIEW}'",
    )
    repo = PROVIDER.repository(tmp_path)
    assert repo.identity == (REPO_HOST, REPO_PATH)
    assert repo.repo_id == GITLAB_PROJECT_ID
    assert env_log.read_text().strip() == "false true"


@pytest.mark.parametrize(
    "repo_view",
    [
        "nope",
        '{"path_with_namespace": "single", "web_url": "https://gitlab.com/single"}',
        '{"path_with_namespace": "org/app"}',
    ],
)
def test_unexpected_repo_view_output(
    tmp_path: Path,
    bin_dir: Path,
    repo_view: str,
) -> None:
    """Malformed ``glab repo view`` JSON raises before running GraphQL."""
    log = script_glab(bin_dir, "{}", repo_view=repo_view)
    with pytest.raises(GitWtError, match="glab repo view printed unexpected output"):
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])
    assert not log.exists()


def test_remote_off_gitlab_raises_unsupported_remote_error(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """A repo with no known GitLab host raises ``UnsupportedRemoteError``."""
    write_script(bin_dir / "glab", f"echo '{GLAB_NOT_ON_GITLAB}' >&2\nexit 1")
    with pytest.raises(UnsupportedRemoteError, match="known GitLab host"):
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        ("ERROR: No token provided", "glab is not authenticated; run: glab auth login"),
        (
            "GET https://gitlab.com/api/v4/projects: 401 Unauthorized",
            "GitLab rejected glab's token; run: glab auth login",
        ),
    ],
)
def test_auth_errors_show_glab_auth_login(
    tmp_path: Path,
    bin_dir: Path,
    stderr: str,
    expected: str,
) -> None:
    """Missing or rejected tokens suggest ``glab auth login``."""
    write_script(bin_dir / "glab", f"echo '{stderr}' >&2\nexit 1")
    with pytest.raises(GitWtError) as caught:
        PROVIDER.merged_change_requests(tmp_path, ["b"])
    assert str(caught.value) == expected


def test_glab_failure_logs_full_stderr_and_surfaces_first_line(
    tmp_path: Path,
    bin_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The error shows glab's first stderr line; full details go to the log."""
    write_script(
        bin_dir / "glab",
        "printf 'ERROR: project not found\\nmore detail\\n' >&2\nexit 1",
    )
    caplog.set_level(logging.WARNING, logger="git_wt")
    with pytest.raises(GitWtError) as caught:
        PROVIDER.repository(tmp_path)
    assert str(caught.value) == "project not found"
    assert "glab repo view failed (exit 1)" in caplog.text
    assert "more detail" in caplog.text


@pytest.mark.usefixtures("glab_missing")
def test_no_branches_or_iids_skips_glab(tmp_path: Path) -> None:
    """Empty inputs return immediately without running glab."""
    assert PROVIDER.change_request_statuses_for_branches(tmp_path, []) == LookupResult(
        {},
    )
    assert PROVIDER.merged_change_requests(tmp_path, []) == {}
    assert PROVIDER.merge_requests_by_iid(tmp_path, []) == {}
    assert PROVIDER.merge_request_statuses(tmp_path, []) == LookupResult({})


def test_both_glab_calls_share_timeout(
    tmp_path: Path,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """GraphQL only gets the time budget remaining after ``glab repo view``."""
    script_glab(bin_dir, '{"data": {"project": {}}}')
    timeouts: list[float | None] = []
    real_run = proc.run

    def run(
        argv: Sequence[str],
        *,
        cwd: Path,
        env: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> ProcessResult:
        timeouts.append(timeout)
        return real_run(argv, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(proc, "run", run)
    limit = 5.0
    PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"], timeout=limit)
    first, second = timeouts
    assert first == limit
    assert second is not None
    assert 0 < second < limit


def test_merged_merge_requests_query_shape_and_commits(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """Merged MR lookup batches branches using ``state: merged`` and collects SHAs."""
    nodes = [
        {
            "iid": "7",
            "diffHeadSha": "head7",
            "commits": {"nodes": [{"sha": "old"}]},
        },
        {"iid": "bad"},
    ]
    payload = {"data": {"project": {"b0": {"nodes": nodes}, "b1": {"nodes": []}}}}
    log = script_glab(bin_dir, json.dumps(payload))
    assert PROVIDER.merged_change_requests(tmp_path, ["u/a", "u/b"]) == {
        "u/a": [
            ChangeRequestCommits(
                7,
                frozenset({"head7", "old"}),
                state=ChangeRequestState.MERGED,
                landed=True,
            ),
        ],
        "u/b": [],
    }
    args = log.read_text().splitlines()
    assert args[:6] == [
        "api",
        "graphql",
        "--hostname",
        REPO_HOST,
        "-f",
        f"fullPath={REPO_PATH}",
    ]
    assert args[-4:] == ["-f", "b0=u/a", "-f", "b1=u/b"]
    query = graphql_query(log)
    assert "state: merged, first: 30, sort: CREATED_DESC" in query


def test_merge_requests_by_iid_pass_strings_and_map_states(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """IIDs are passed as GraphQL String! variables and states map to landed."""
    project_data = {
        "n0": {
            "iid": "1",
            "webUrl": f"https://{REPO_HOST}/{REPO_PATH}/-/merge_requests/1",
            "state": "merged",
            "diffHeadSha": "h1",
            "commits": {"nodes": [{"sha": "c1"}]},
        },
        "n1": {
            "iid": "2",
            "webUrl": f"https://{REPO_HOST}/{REPO_PATH}/-/merge_requests/2",
            "state": "closed",
            "diffHeadSha": "h2",
            "commits": {"nodes": []},
        },
        "n2": None,
    }
    log = script_glab(bin_dir, json.dumps({"data": {"project": project_data}}))
    found = PROVIDER.merge_requests_by_iid(tmp_path, [1, 2, 3])
    assert sorted(found) == [1, 2]
    assert found[1].landed is True
    assert found[1].commits == frozenset({"h1", "c1"})
    assert found[2].landed is False
    assert found[2].state is ChangeRequestState.CLOSED
    args = log.read_text().splitlines()
    assert "-f" in args
    assert "n0=1" in args
    assert "$n0: String!" in graphql_query(log)


@pytest.mark.parametrize(
    ("pipeline", "checks"),
    [
        (None, ChecksState.NONE),
        ("SUCCESS", ChecksState.PASSING),
        ("RUNNING", ChecksState.PENDING),
        ("PENDING", ChecksState.PENDING),
        ("CREATED", ChecksState.PENDING),
        ("MANUAL", ChecksState.PENDING),
        ("FAILED", ChecksState.FAILING),
        ("CANCELED", ChecksState.FAILING),
        ("SKIPPED", ChecksState.NONE),
    ],
)
def test_pipeline_status_maps_to_checks_state(
    tmp_path: Path,
    bin_dir: Path,
    pipeline: str | None,
    checks: ChecksState,
) -> None:
    """GitLab headPipeline statuses map to normalized ChecksState values."""
    script_graphql(bin_dir, {"b0": [mr_status_node("1", pipeline, state="opened")]})
    status = PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"]).found[
        "u/a"
    ]
    assert status.checks is checks


@pytest.mark.parametrize(
    ("fields", "expected_review"),
    [
        (
            {"approved": True, "detailedMergeStatus": "MERGEABLE"},
            ReviewDecision.APPROVED,
        ),
        (
            {"approved": False, "detailedMergeStatus": "NOT_APPROVED"},
            ReviewDecision.REVIEW_REQUIRED,
        ),
        (
            {"approved": True, "detailedMergeStatus": "REQUESTED_CHANGES"},
            ReviewDecision.CHANGES_REQUESTED,
        ),
        (
            {
                "approved": False,
                "detailedMergeStatus": "MERGEABLE",
                "reviewers": {
                    "nodes": [
                        {
                            "mergeRequestInteraction": {
                                "reviewState": "REQUESTED_CHANGES",
                            },
                        },
                    ],
                },
            },
            ReviewDecision.CHANGES_REQUESTED,
        ),
        (
            {"approved": False, "detailedMergeStatus": "MERGEABLE"},
            ReviewDecision.NONE,
        ),
    ],
)
def test_review_decision_mapping(
    tmp_path: Path,
    bin_dir: Path,
    fields: dict[str, object],
    expected_review: ReviewDecision,
) -> None:
    """GitLab approval and reviewer states normalize to ReviewDecision."""
    node = mr_status_node("1", "SUCCESS", state="opened", **fields)
    script_graphql(bin_dir, {"b0": [node]})
    status = PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"]).found[
        "u/a"
    ]
    assert status.review is expected_review


def test_http_200_graphql_partial_and_global_errors(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """GitLab GraphQL errors inside exit-0 JSON mark affected aliases unknown."""
    partial = {
        "data": {
            "project": {
                "b0": {"nodes": [mr_status_node("1", "SUCCESS", state="opened")]},
                "b1": {"nodes": [mr_status_node("2", "SUCCESS", state="opened")]},
            },
        },
        "errors": [{"path": ["project", "b1", "headPipeline"], "message": "Forbidden"}],
    }
    script_glab(bin_dir, json.dumps(partial), exit_code=0)
    result = PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a", "u/b"])
    assert result.found.keys() == {"u/a"}
    assert result.unknown == {"u/b"}
    assert result.problem == "Forbidden"

    global_err = {
        "data": {"project": None},
        "errors": [{"message": "Internal error"}],
    }
    script_glab(bin_dir, json.dumps(global_err), exit_code=0)
    with pytest.raises(GitWtError, match="Internal error"):
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])

    # Commit lookups (merged + by_iid) must raise on HTTP-200 partial alias errors.
    script_glab(bin_dir, json.dumps(partial), exit_code=0)
    with pytest.raises(GitWtError, match="Forbidden"):
        PROVIDER.merged_change_requests(tmp_path, ["u/a", "u/b"])

    partial_iids = {
        "data": {"project": {"n0": {"iid": "1"}, "n1": {"iid": "2"}}},
        "errors": [{"path": ["project", "n1", "commits"], "message": "Forbidden"}],
    }
    script_glab(bin_dir, json.dumps(partial_iids), exit_code=0)
    with pytest.raises(GitWtError, match="Forbidden"):
        PROVIDER.merge_requests_by_iid(tmp_path, [1, 2])


def test_nonzero_graphql_exit_with_empty_stderr_surfaces_stdout_error(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """Non-zero glab GraphQL exit with empty stderr surfaces JSON error message."""
    err_payload = {
        "errors": [{"message": "Field foo does not exist on type MergeRequest"}],
    }
    script_glab(bin_dir, json.dumps(err_payload), exit_code=1)
    with pytest.raises(GitWtError, match="Field foo does not exist"):
        PROVIDER.view_change_request(tmp_path, ChangeRequestNumber(12))
    with pytest.raises(GitWtError, match="Field foo does not exist"):
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])


def test_view_merge_request_by_iid_and_head_including_deleted_fork(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """View extracts fork path, project ID, and handles a deleted source fork."""
    deleted_fork = {
        "data": {
            "project": {
                "id": "gid://gitlab/Project/77",
                "mergeRequest": {
                    "iid": "9",
                    "webUrl": MR_URL,
                    "sourceBranch": "patch",
                    "author": None,
                    "sourceProject": None,
                    "targetProject": {"fullPath": REPO_PATH},
                },
            },
        },
    }
    script_glab(bin_dir, json.dumps(deleted_fork))
    view = PROVIDER.view_change_request(tmp_path, ChangeRequestNumber(9))
    assert view == ChangeRequestView(
        number=9,
        url=MR_URL,
        author="",
        head_ref="patch",
        head_owner="",
        from_fork=True,
        repo_id="77",
    )

    by_branch = {
        "data": {
            "project": {
                "id": "gid://gitlab/Project/77",
                "mergeRequests": {
                    "nodes": [
                        {
                            "iid": "10",
                            "webUrl": MR_URL,
                            "sourceBranch": "feature",
                            "author": {"username": "orguser"},
                            "sourceProject": {"fullPath": REPO_PATH},
                            "targetProject": {"fullPath": REPO_PATH},
                        },
                        {
                            "iid": "11",
                            "webUrl": MR_URL,
                            "sourceBranch": "feature",
                            "author": {"username": "ghost"},
                            "sourceProject": None,
                            "targetProject": {"fullPath": REPO_PATH},
                        },
                        {
                            "iid": "12",
                            "webUrl": MR_URL,
                            "sourceBranch": "feature",
                            "author": {"username": "alice"},
                            "sourceProject": {"fullPath": "alice/app"},
                            "targetProject": {"fullPath": REPO_PATH},
                        },
                    ],
                },
            },
        },
    }
    script_glab(bin_dir, json.dumps(by_branch))
    fork_view = PROVIDER.view_change_request(
        tmp_path,
        ChangeRequestHead("alice", "feature"),
    )
    assert (fork_view.from_fork, fork_view.number, fork_view.head_owner) == (
        True,
        12,
        "alice/app",
    )
    # Single-segment namespace shorthand must not match a same-repo MR.
    with pytest.raises(GitWtError, match="no merge request found for org:feature"):
        PROVIDER.view_change_request(tmp_path, ChangeRequestHead("org", "feature"))

    not_found = {"data": {"project": {"id": "77", "mergeRequest": None}}}
    script_glab(bin_dir, json.dumps(not_found))
    with pytest.raises(GitWtError, match="no merge request !99 found"):
        PROVIDER.view_change_request(tmp_path, ChangeRequestNumber(99))

    gql_error = {"data": {"project": None}, "errors": [{"message": "Access denied"}]}
    script_glab(bin_dir, json.dumps(gql_error), exit_code=0)
    with pytest.raises(GitWtError, match="Access denied"):
        PROVIDER.view_change_request(tmp_path, ChangeRequestNumber(12))

    null_project = {"data": {"project": None}}
    script_glab(bin_dir, json.dumps(null_project), exit_code=0)
    with pytest.raises(GitWtError, match="unexpected output"):
        PROVIDER.view_change_request(tmp_path, ChangeRequestNumber(12))


def test_checkout_disables_submodules_and_prompts(
    tmp_path: Path,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checkout passes --branch, disables submodules, and suppresses prompts."""
    log = tmp_path / "out"
    script = (
        f'printf "%s\\n" "$GLAB_CHECK_UPDATE" "$GLAB_NO_PROMPT" "$@" > "{log}"\n'
        f'git config --get-regexp "^submodule" >> "{log}"'
    )
    write_script(bin_dir / "glab", script)
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'submodule.recurse'='true'")
    PROVIDER.checkout_change_request(tmp_path, 12, "mr/alice/mr-12-feature")
    lines = log.read_text().splitlines()
    assert lines[:7] == [
        "false",
        "true",
        "mr",
        "checkout",
        "12",
        "--branch",
        "mr/alice/mr-12-feature",
    ]
    assert lines[-1] == "submodule.recurse false"


# ---------------------------------------------------------------------------
# End-to-end CLI workflows on a GitLab project
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ref_arg",
    [
        "12",
        "mr-12",
        "!12",
        "pr-12",
        f"https://gitlab.com/{GITLAB_PROJECT_PATH}/-/merge_requests/12/diffs",
        "alice/app:feature",
    ],
)
def test_gitlab_add_remote_checks_out_under_mr_prefix(
    project: Project,
    origin: Path,
    runner: CliRunner,
    mr_glab: Path,
    ref_arg: str,
) -> None:
    """All ref forms check out GitLab MRs under mr/<author>/mr-<N>-<head>."""
    head = publish_merge_request(origin, 12, {"fix.txt": "fix\n"})
    result = runner.invoke(cli, ["add", "--remote", ref_arg])
    assert result.exit_code == ExitCode.OK, result.output
    assert "(merge request !12)" in result.output
    path = project.worktree_path(FORK_MR_BRANCH)
    assert branch_of(path) == FORK_MR_BRANCH
    assert git(path, "rev-parse", "HEAD").strip() == head
    assert (path / "fix.txt").read_text() == "fix\n"
    expected_url = f"https://gitlab.com/{GITLAB_PROJECT_PATH}/-/merge_requests/12"
    config = git(project.main, "config", "--get-regexp", r"^branch\.mr/")
    assert config.splitlines() == [
        f"branch.{FORK_MR_BRANCH}.git-wt-pr-url {expected_url}",
        f"branch.{FORK_MR_BRANCH}.git-wt-pr-head alice/app:feature",
        f"branch.{FORK_MR_BRANCH}.git-wt-pr-oid {head}",
        f"branch.{FORK_MR_BRANCH}.git-wt-pr-project-id {GITLAB_PROJECT_ID}",
    ]
    assert mr_glab.exists()


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_add_same_repo_mr_and_switch_offline(
    project: Project,
    origin: Path,
    runner: CliRunner,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same-repo MRs track their source branch and switch resolves mr-13 offline."""
    publish_merge_request(origin, 13, {"login.txt": "ok\n"}, head="fix/login")
    result = runner.invoke(cli, ["add", "--remote", "13"])
    assert result.exit_code == ExitCode.OK, result.output
    path = project.worktree_path(SAME_REPO_MR_BRANCH)
    assert upstream_of(path) == "origin/fix/login"
    # Switch works without gh or glab on PATH.
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: None if name in {"gh", "glab"} else real_which(name),
    )
    for query in ("mr-13", "13", "!13", "fix/login"):
        cd_file.write_text("")
        switched = runner.invoke(
            cli,
            ["switch", query],
            env={CD_FILE_ENV: str(cd_file)},
        )
        assert switched.exit_code == ExitCode.OK, switched.output
        assert same_path(cd_file.read_text(), path)


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_add_refuses_other_repo_url_with_glab_hint(
    runner: CliRunner,
) -> None:
    """A URL for another GitLab project reports the glab remote_alias fix."""
    result = runner.invoke(
        cli,
        ["add", "--remote", "https://gitlab.com/other/team/app/-/merge_requests/12"],
    )
    assert result.exit_code == ExitCode.FAILURE
    assert "gitlab.com/other/team/app is not this project's repository" in result.output
    assert "glab config set remote_alias <remote>" in result.output


@pytest.mark.usefixtures("glab_missing")
def test_gitlab_add_without_glab_reports_install_hint(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing glab reports the glab install URL."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config("gitlab"))
    result = runner.invoke(cli, ["add", "--remote", "12"])
    assert result.exit_code == ExitCode.FAILURE
    assert "glab is not installed" in result.output


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_pull_force_discards_dirty_tracked_changes(
    project: Project,
    origin: Path,
    runner: CliRunner,
) -> None:
    """``pull --force`` resets tracked edits before ``glab mr checkout --force``."""
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    write_files(path, {"fix.txt": "local-edit\n", "notes.tmp": "keep\n"})
    new_head = publish_merge_request(origin, 12, {"fix.txt": "v2\n"})
    blocked = runner.invoke(cli, ["pull", "mr-12"])
    assert blocked.exit_code == ExitCode.GIT
    assert "has local changes" in blocked.output
    forced = runner.invoke(cli, ["pull", "mr-12", "--force"])
    assert forced.exit_code == ExitCode.OK, forced.output
    assert f"Updated mr-12 to {new_head[:7]}" in forced.output
    assert git(path, "rev-parse", "HEAD").strip() == new_head
    assert (path / "fix.txt").read_text() == "v2\n"
    assert (path / "notes.tmp").read_text() == "keep\n"


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_list_renders_bang_symbols_checks_and_reviews(
    project: Project,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``git-wt list`` formats GitLab MRs with ``!N``, checks, and review states."""
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    for topic in ("open", "draft", "changes", "merged", "closed", "local"):
        make_worktree(project, f"u/test/{topic}")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    rows = [line.split(maxsplit=3) for line in result.stdout.splitlines()]
    pairs = [[row[0], *row[3:]] for row in rows]
    assert pairs == [
        ["changes", "!44 open ✗ changes requested"],
        ["closed", "!45 closed"],
        ["draft", "!43 draft ●"],
        ["local", "local"],
        ["merged", "!42 merged"],
        ["mr-12", "!12 open ✓ approved"],
        ["open", "!41 open ✓ approved"],
    ]
    monkeypatch.setattr(console, "stdout_is_terminal", lambda: True)
    tty_result = runner.invoke(cli, ["list"])
    link = (
        f"\x1b]8;;https://gitlab.com/{GITLAB_PROJECT_PATH}/-/merge_requests/41"
        "\x1b\\!41\x1b]8;;\x1b\\"
    )
    assert f"{link} open" in tty_result.stdout


def test_gitlab_remove_and_remove_merged(
    project: Project,
    origin: Path,
    runner: CliRunner,
    mr_glab: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``remove --merged`` removes merged MRs with ``!`` symbols and skips closed."""
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    mr_path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    merged_path = make_worktree(project, "u/test/merged")
    commit_files(merged_path, {"work.txt": "done\n"})
    monkeypatch.setenv("FAKE_GLAB_STATE", "closed")
    dry = runner.invoke(cli, ["remove", "--merged", "--dry-run"])
    assert dry.exit_code == ExitCode.OK, dry.output
    assert "Worktrees with a merged merge request (1):" in dry.output
    assert "u/test/merged  (!42)" in dry.output
    assert "merge request !12 was closed without landing; skipped" in dry.output
    assert "git-wt remove mr-12" in dry.output
    dry_calls = mr_glab.read_text().splitlines()
    assert sum(" repo view " in call for call in dry_calls) == 1
    removed = runner.invoke(cli, ["remove", "--merged", "--yes"])
    assert removed.exit_code == ExitCode.OK, removed.output
    assert not merged_path.exists()
    assert mr_path.exists()
    assert "u/test/merged" not in local_branches(project)
    # Once MR 12 merges, remove --merged deletes its worktree too.
    monkeypatch.setenv("FAKE_GLAB_STATE", "merged")
    removed_mr = runner.invoke(cli, ["remove", "--merged", "--yes"])
    assert removed_mr.exit_code == ExitCode.OK, removed_mr.output
    assert not mr_path.exists()
    assert FORK_MR_BRANCH not in local_branches(project)


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_remove_single_branch_and_mr_unpushed_checks(
    project: Project,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Single ``remove`` verifies unpushed commits against merged/open GitLab MRs."""
    merged_path = make_worktree(project, "u/test/merged")
    old_tip = git(merged_path, "rev-parse", "HEAD").strip()
    commit_files(merged_path, {"work.txt": "done\n"})
    monkeypatch.setenv("FAKE_GLAB_OID", old_tip)
    blocked = runner.invoke(cli, ["remove", "merged"])
    assert blocked.exit_code == ExitCode.FAILURE
    assert "commits that are on no remote" in blocked.output
    monkeypatch.delenv("FAKE_GLAB_OID")
    ok = runner.invoke(cli, ["remove", "merged"])
    assert ok.exit_code == ExitCode.OK, ok.output
    assert "is in merged merge request !42" in ok.output

    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    mr_path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    commit_files(mr_path, {"extra.txt": "mine\n"})
    tip = git(mr_path, "rev-parse", "HEAD").strip()
    blocked_mr = runner.invoke(cli, ["remove", "mr-12"])
    assert blocked_mr.exit_code == ExitCode.FAILURE
    assert "not in merge request !12 or on any remote" in blocked_mr.output
    monkeypatch.setenv("FAKE_GLAB_COMMITS", tip)
    ok_mr = runner.invoke(cli, ["remove", "mr-12"])
    assert ok_mr.exit_code == ExitCode.OK, ok_mr.output
    assert "is in merge request !12" in ok_mr.output
    assert not mr_path.exists()


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_repair_updates_mr_urls_by_project_id_after_project_move(
    project: Project,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``git-wt repair`` rewrites GitLab MR URLs when project_id matches new path."""
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    publish_merge_request(origin, 13, {"other.txt": "v1\n"})
    publish_merge_request(origin, 14, {"other-host.txt": "v1\n"})
    make_mr_worktree(
        project,
        12,
        FORK_MR_BRANCH,
        "alice/app:feature",
        project_id=GITLAB_PROJECT_ID,
    )
    change_requests.record_checkout_url(
        project.main,
        FORK_MR_BRANCH,
        "https://gitlab.com/org/old-team/old-app/-/merge_requests/12",
    )
    make_mr_worktree(
        project,
        13,
        SAME_REPO_MR_BRANCH,
        "fix/login",
        project_id="9999",
    )
    change_requests.record_checkout_url(
        project.main,
        SAME_REPO_MR_BRANCH,
        "https://gitlab.com/org/unrelated/app/-/merge_requests/13",
    )
    other_host_branch = "mr/carol/mr-14-other"
    make_mr_worktree(
        project,
        14,
        other_host_branch,
        "carol/app:other",
        project_id=GITLAB_PROJECT_ID,
    )
    change_requests.record_checkout_url(
        project.main,
        other_host_branch,
        "https://gitlab.example.com/org/other/app/-/merge_requests/14",
    )
    monkeypatch.setenv("FAKE_GLAB_REPO_PATH", "org/new-team/renamed-app")
    result = runner.invoke(cli, ["repair"])
    assert result.exit_code == ExitCode.OK, result.output
    expected_new = "https://gitlab.com/org/new-team/renamed-app/-/merge_requests/12"
    assert f"Updated merge request URL for {FORK_MR_BRANCH} to {expected_new}" in (
        result.output
    )
    checkouts = worktree.change_request_checkouts(project)
    assert checkouts[FORK_MR_BRANCH].url == change_requests.parse_url(expected_new)
    assert checkouts[SAME_REPO_MR_BRANCH].url == change_requests.parse_url(
        "https://gitlab.com/org/unrelated/app/-/merge_requests/13",
    )
    assert checkouts[other_host_branch].url == change_requests.parse_url(
        "https://gitlab.example.com/org/other/app/-/merge_requests/14",
    )


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_hook_worktree_create_accepts_mr_id(
    project: Project,
    origin: Path,
    runner: CliRunner,
) -> None:
    """Claude Code's worktree-create hook checks out ``mr-12`` on a GitLab repo."""
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    payload = json.dumps({"name": "mr-12", "cwd": str(project.main)})
    result = runner.invoke(cli, ["hook", "worktree-create"], input=payload)
    assert result.exit_code == ExitCode.OK, result.output
    expected = project.worktree_path(FORK_MR_BRANCH)
    assert same_path(result.stdout.strip(), expected)
    assert branch_of(expected) == FORK_MR_BRANCH


def test_gitlab_switch_accepts_fork_namespace_shorthand(
    project: Project,
    origin: Path,
    runner: CliRunner,
    mr_glab: Path,
    cd_file: Path,
) -> None:
    """``switch alice:feature`` matches a GitLab fork ``alice/app:feature``."""
    del mr_glab
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    result = runner.invoke(
        cli,
        ["switch", "alice:feature"],
        env={CD_FILE_ENV: str(cd_file)},
    )
    assert result.exit_code == ExitCode.OK, result.output
    assert same_path(cd_file.read_text(), path)


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_pull_force_leaves_submodules_alone_during_reset(
    project: Project,
    origin: Path,
    runner: CliRunner,
    submodule: SubmoduleRepo,
) -> None:
    """``pull --force`` resets tracked edits without recursing into submodules."""
    publish_merge_request(
        origin,
        12,
        {"fix.txt": "v1\n"},
        submodule_path_to_commit={SUBMODULE: submodule.first},
    )
    added = runner.invoke(cli, ["add", "--remote", "12"])
    assert added.exit_code == ExitCode.OK, added.output
    path = project.worktree_path(FORK_MR_BRANCH)
    # Conflict markers in .gitmodules would abort git reset --hard if submodule.recurse
    # were not disabled.
    write_files(path, {".gitmodules": "<<<<<<< HEAD\n=======\n>>>>>>> theirs\n"})
    new_head = publish_merge_request(
        origin,
        12,
        {"fix.txt": "v2\n"},
        submodule_path_to_commit={SUBMODULE: submodule.second},
    )
    pulled = runner.invoke(cli, ["pull", "mr-12", "--force"])
    assert pulled.exit_code == ExitCode.OK, pulled.output
    assert git(path, "rev-parse", "HEAD").strip() == new_head
    assert git(path / SUBMODULE, "rev-parse", "HEAD").strip() == submodule.second


def test_gitlab_list_calls_repo_view_once_for_branches_and_checkouts(
    project: Project,
    origin: Path,
    runner: CliRunner,
    mr_glab: Path,
) -> None:
    """``list`` resolves repository once when querying both branches and checkouts."""
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    make_worktree(project, "u/test/open")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    calls = mr_glab.read_text().splitlines()
    assert sum(" repo view " in call for call in calls) == 1


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_fork_hooks_skipped_including_deleted_fork_and_hook_create(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
) -> None:
    """GitLab fork MRs (including deleted forks) skip post_create hooks cleanly."""
    write_config(
        project,
        make_provider_config("gitlab", base=make_config(post_create=["touch ran"])),
    )
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    added = runner.invoke(cli, ["add", "--remote", "12"])
    assert added.exit_code == ExitCode.OK, added.output
    assert "code from alice/app's fork" in added.output
    path = project.worktree_path(FORK_MR_BRANCH)
    assert not (path / "ran").exists()
    git(project.main, "worktree", "remove", str(path))
    git(project.main, "branch", "-D", FORK_MR_BRANCH)

    hook_payload = json.dumps({"name": "mr-12", "cwd": str(project.main)})
    hooked = runner.invoke(cli, ["hook", "worktree-create"], input=hook_payload)
    assert hooked.exit_code == ExitCode.OK, hooked.output
    assert "code from alice/app's fork" in hooked.stderr
    assert not (path / "ran").exists()

    # Deleted fork (sourceProject: null) must say "a fork", never "'s fork".
    publish_merge_request(origin, 15, {"gone.txt": "v1\n"})
    deleted_view = json.dumps(
        {
            "data": {
                "project": {
                    "id": f"gid://gitlab/Project/{GITLAB_PROJECT_ID}",
                    "mergeRequest": {
                        "iid": "15",
                        "webUrl": (
                            f"https://gitlab.com/{GITLAB_PROJECT_PATH}"
                            "/-/merge_requests/15"
                        ),
                        "sourceBranch": "patch",
                        "author": None,
                        "sourceProject": None,
                        "targetProject": {"fullPath": GITLAB_PROJECT_PATH},
                    },
                },
            },
        },
    )
    repo_json = json.dumps(
        {
            "id": int(GITLAB_PROJECT_ID),
            "path_with_namespace": GITLAB_PROJECT_PATH,
            "web_url": f"https://gitlab.com/{GITLAB_PROJECT_PATH}",
        },
    )
    write_script(
        bin_dir / "glab",
        f"""case "$1 $2" in
    "repo view")
        cat <<'JSON'
{repo_json}
JSON
        ;;
    "api graphql")
        cat <<'JSON'
{deleted_view}
JSON
        ;;
    "mr checkout")
        git fetch -q origin "refs/merge-requests/15/head:$5" && git checkout -q "$5"
        ;;
esac""",
    )
    deleted = runner.invoke(cli, ["add", "--remote", "15"])
    assert deleted.exit_code == ExitCode.OK, deleted.output
    assert "code from a fork" in deleted.output
    assert "'s fork" not in deleted.output
    assert not (project.worktree_path("mr/ghost/mr-15-patch") / "ran").exists()


@pytest.mark.usefixtures("mr_glab")
def test_gitlab_failed_pull_force_restores_dirty_edits_and_checkout_rolls_back(
    project: Project,
    origin: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failed ``pull --force`` restores tracked edits; failed ``add`` rolls back."""
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    monkeypatch.setenv("FAKE_GLAB_CHECKOUT_FAILS", "1")
    failed_add = runner.invoke(cli, ["add", "--remote", "12"])
    assert failed_add.exit_code == ExitCode.FAILURE
    assert "Rolling back" in failed_add.output
    assert FORK_MR_BRANCH not in local_branches(project)

    path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    write_files(path, {"fix.txt": "unstaged\n", "staged.txt": "staged\n"})
    git(path, "add", "staged.txt")
    failed_pull = runner.invoke(cli, ["pull", "mr-12", "--force"])
    assert failed_pull.exit_code == ExitCode.FAILURE
    assert (path / "fix.txt").read_text() == "unstaged\n"
    assert (path / "staged.txt").read_text() == "staged\n"
    assert git(path, "diff", "--cached", "--name-only").strip() == "staged.txt"
    assert git(path, "stash", "list").strip() == ""


def test_gitlab_repair_filters_providers_fallback_warning_and_relative_root(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Repair skips unrelated providers, warns as MR on fallback, stays idempotent."""
    monkeypatch.chdir(project.main)
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    change_requests.record_checkout_url(
        project.main,
        FORK_MR_BRANCH,
        "https://gitlab.com/org/old/app/-/merge_requests/12",
    )
    gh_log = project.root / "gh-ran"
    write_script(bin_dir / "gh", f'touch "{gh_log}"\necho "boom" >&2\nexit 1')
    write_script(bin_dir / "glab", FAKE_MR_GLAB)
    # Auto mode with only a GitLab checkout must skip gh completely.
    repaired = runner.invoke(cli, ["repair"])
    assert repaired.exit_code == ExitCode.OK, repaired.output
    assert not gh_log.exists()
    assert f"https://gitlab.com/{GITLAB_PROJECT_PATH}/-/merge_requests/12" in (
        repaired.output
    )

    # With both GitHub and GitLab checkouts, gh UnsupportedRemote falls through to
    # glab and warns using GitLab's merge request terminology on glab auth failure.
    publish_pull_request(origin, 7, {"pr.txt": "v1\n"})
    make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature")
    write_script(bin_dir / "gh", f"echo '{GH_NOT_ON_GITHUB}' >&2\nexit 1")
    write_script(bin_dir / "glab", "echo 'ERROR: No token provided' >&2\nexit 1")
    fallback = runner.invoke(cli, ["repair"])
    assert fallback.exit_code == ExitCode.OK, fallback.output
    assert "merge request URLs not checked: glab is not authenticated" in (
        fallback.output
    )

    # Relative URL root deployment stays idempotent across repeated repair runs.
    rel_url = "https://code.corp.com/gitlab/org/app/-/merge_requests/12"
    change_requests.record_checkout_url(project.main, FORK_MR_BRANCH, rel_url)
    write_config(project, make_provider_config("gitlab"))
    write_script(
        bin_dir / "glab",
        f'echo \'{{"id": {GITLAB_PROJECT_ID}, "path_with_namespace": "org/app", '
        '"web_url": "https://code.corp.com/gitlab/org/app"}\'',
    )
    again = runner.invoke(cli, ["repair"])
    assert again.exit_code == ExitCode.OK, again.output
    assert "Already up to date" in again.output


def test_gitlab_list_mixed_worktrees_warns_unknown_when_repo_view_fails(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When repo view fails with both branches and MR checkouts, list marks unknown."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config("gitlab"))
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    make_worktree(project, "u/test/open")
    write_script(bin_dir / "glab", "echo 'ERROR: No token provided' >&2\nexit 1")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    rows = [line.split(maxsplit=3) for line in result.stdout.splitlines()]
    assert [[row[0], *row[3:]] for row in rows] == [
        ["mr-12", "unknown"],
        ["open", "unknown"],
    ]
    assert (
        result.stderr == f"{console.WARNING} merge requests unknown: "
        "glab is not authenticated; run: glab auth login\n"
    )


def test_gitlab_non_force_pull_rechecks_local_changes_after_network_lookup(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Edits made during ``_change_request_commits_exist_remotely`` stop pull."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config("gitlab"))
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    commit_files(path, {"more.txt": "more\n"})
    tip = git(path, "rev-parse", "HEAD").strip()
    checkout_called = project.root / "checkout-called"
    mr_json = json.dumps(
        {
            "data": {
                "project": {
                    "n0": {
                        "iid": "12",
                        "webUrl": (
                            f"https://gitlab.com/{GITLAB_PROJECT_PATH}"
                            "/-/merge_requests/12"
                        ),
                        "state": "opened",
                        "diffHeadSha": tip,
                        "commits": {"nodes": [{"sha": tip}]},
                    },
                },
            },
        },
    )
    repo_json = json.dumps(
        {
            "id": int(GITLAB_PROJECT_ID),
            "path_with_namespace": GITLAB_PROJECT_PATH,
            "web_url": f"https://gitlab.com/{GITLAB_PROJECT_PATH}",
        },
    )
    write_script(
        bin_dir / "glab",
        f"""case "$1 $2" in
    "repo view")
        cat <<'JSON'
{repo_json}
JSON
        ;;
    "api graphql")
        printf 'late edit\\n' > "{path / "late.txt"}"
        cat <<'JSON'
{mr_json}
JSON
        ;;
    "mr checkout")
        touch "{checkout_called}"
        exit 0
        ;;
esac""",
    )
    result = runner.invoke(cli, ["pull", "mr-12"])
    assert result.exit_code == ExitCode.GIT
    assert "has local changes" in result.output
    assert not checkout_called.exists()
    assert (path / "late.txt").read_text() == "late edit\n"


def test_gitlab_restore_edits_edge_cases_and_use_config_only(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``pull --force`` restores across partial writes, Ctrl-C, and missing identity."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config("gitlab"))
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")

    # 1. Works even with user.useConfigOnly=true and no git user.name/email.
    git(project.main, "config", "--unset", "user.name")
    git(project.main, "config", "--unset", "user.email")
    git(project.main, "config", "user.useConfigOnly", "true")
    for var in (
        "GIT_AUTHOR_NAME",
        "GIT_AUTHOR_EMAIL",
        "GIT_COMMITTER_NAME",
        "GIT_COMMITTER_EMAIL",
    ):
        monkeypatch.delenv(var, raising=False)
    # 2. glab partially dirties tracked file before exiting 1 with HEAD unchanged.
    write_files(path, {"fix.txt": "my-edit\n", "staged.txt": "my-staged\n"})
    git(path, "add", "staged.txt")
    write_script(
        bin_dir / "glab",
        'printf "partial\\n" > fix.txt\necho "glab: partial fail" >&2\nexit 1',
    )
    failed = runner.invoke(cli, ["pull", "mr-12", "--force"])
    assert failed.exit_code == ExitCode.FAILURE
    assert (path / "fix.txt").read_text() == "my-edit\n"
    assert (path / "staged.txt").read_text() == "my-staged\n"
    assert git(path, "diff", "--cached", "--name-only").strip() == "staged.txt"

    # 3. KeyboardInterrupt during proc.stream restores edits and propagates.
    def interrupt(*_args: object, **_kwargs: object) -> NoReturn:
        raise KeyboardInterrupt

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(proc, "stream", interrupt)
        with pytest.raises(KeyboardInterrupt):
            PROVIDER.checkout_change_request(path, 12, FORK_MR_BRANCH, force=True)
    assert (path / "fix.txt").read_text() == "my-edit\n"
    assert (path / "staged.txt").read_text() == "my-staged\n"


def test_gitlab_restore_edits_warns_on_collision_moved_head_and_conflict(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore failures warn with recovery SHA; unmerged conflicts warn and recover."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config("gitlab"))
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    write_files(path, {"fix.txt": "my-edit\n", "staged.txt": "my-staged\n"})
    git(path, "add", "staged.txt")

    # 1. Colliding untracked file during failed glab warns with recovery SHA.
    write_script(
        bin_dir / "glab",
        'printf "blocker\\n" > staged.txt\nexit 1',
    )
    collision = runner.invoke(cli, ["pull", "mr-12", "--force"])
    assert collision.exit_code == ExitCode.FAILURE
    assert "glab mr checkout failed (exit 1)" in collision.output
    assert "could not restore local changes" in collision.output
    assert "stash apply --index " in collision.output
    (path / "staged.txt").unlink()
    git(path, "reset", "--hard", "-q")

    # 2. Moving HEAD before failing warns with recovery SHA without re-applying.
    new_head = publish_merge_request(origin, 12, {"fix.txt": "v2\n"})
    write_files(path, {"fix.txt": "before-move\n"})
    write_script(
        bin_dir / "glab",
        "git fetch -q origin refs/merge-requests/12/head && "
        "git reset -q --hard FETCH_HEAD && exit 1",
    )
    moved = runner.invoke(cli, ["pull", "mr-12", "--force"])
    assert moved.exit_code == ExitCode.FAILURE
    assert git(path, "rev-parse", "HEAD").strip() == new_head
    assert (path / "fix.txt").read_text() == "v2\n"
    assert "HEAD moved during failed checkout" in moved.output
    assert "stash apply --index " in moved.output

    # 3. Unmerged conflict index warns on snapshot failure and still recovers.
    git(path, "checkout", "-q", "-b", "conflict-side")
    commit_files(path, {"fix.txt": "side\n"})
    git(path, "checkout", "-q", FORK_MR_BRANCH)
    commit_files(path, {"fix.txt": "ours\n"})
    proc.run(["git", "merge", "conflict-side"], cwd=path)
    write_script(bin_dir / "glab", FAKE_MR_GLAB)
    recovered = runner.invoke(cli, ["pull", "mr-12", "--force"])
    assert recovered.exit_code == ExitCode.OK, recovered.output
    assert "could not snapshot local changes before reset" in recovered.output
    assert git(path, "rev-parse", "HEAD").strip() == new_head


def test_gitlab_remove_mr_respects_timeout_under_lock(
    project: Project,
    origin: Path,
    bin_dir: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``remove mr-12`` bounds its MR commit check by ``MERGED_PR_TIMEOUT``."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config("gitlab"))
    publish_merge_request(origin, 12, {"fix.txt": "v1\n"})
    path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")
    commit_files(path, {"extra.txt": "mine\n"})
    write_script(bin_dir / "glab", f"exec sleep {SLOW_GLAB_SECONDS}")
    monkeypatch.setattr(worktree, "MERGED_PR_TIMEOUT", 0.3)
    started = time.monotonic()
    result = runner.invoke(cli, ["remove", "mr-12"])
    assert time.monotonic() - started < SLOW_GLAB_SECONDS
    assert result.exit_code == ExitCode.FAILURE
    assert "merge requests not checked for" in result.output
    assert "glab did not answer within 0.3s" in result.output


@pytest.mark.usefixtures("providers_missing")
def test_dual_provider_pr_and_mr_worktrees_disambiguate_by_prefix_and_branch(
    project: Project,
    origin: Path,
    runner: CliRunner,
    cd_file: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #12 and MR !12 coexist cleanly across switch, list, and worktree_ids."""
    monkeypatch.chdir(project.main)
    publish_pull_request(origin, 12, {"gh.txt": "gh\n"})
    publish_merge_request(origin, 12, {"gl.txt": "gl\n"})
    pr_branch = "pr/alice/pr-12-feature"
    pr_path = make_pr_worktree(project, 12, pr_branch, "alice:feature")
    mr_path = make_mr_worktree(project, 12, FORK_MR_BRANCH, "alice/app:feature")

    for query, expected in (
        ("pr-12", pr_path),
        ("#12", pr_path),
        (pr_branch, pr_path),
        ("mr-12", mr_path),
        ("!12", mr_path),
        (FORK_MR_BRANCH, mr_path),
    ):
        cd_file.write_text("")
        switched = runner.invoke(
            cli,
            ["switch", query],
            env={CD_FILE_ENV: str(cd_file)},
        )
        assert switched.exit_code == ExitCode.OK, f"{query}: {switched.output}"
        assert same_path(cd_file.read_text(), expected), query

    ambiguous = runner.invoke(cli, ["switch", "12"])
    assert ambiguous.exit_code == ExitCode.FAILURE
    assert "several worktrees hold" in ambiguous.output

    listed = runner.invoke(cli, ["list"])
    assert listed.exit_code == ExitCode.OK, listed.output
    first_columns = [line.split()[0] for line in listed.stdout.splitlines()]
    assert first_columns == ["mr-12", "pr-12"]


def test_gitlab_add_remote_ignores_stale_github_pr_branch_with_same_number(
    project: Project,
    origin: Path,
    runner: CliRunner,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``add --remote`` ignores a stale GitHub PR #12 when targeting GitLab MR !12."""
    monkeypatch.chdir(project.main)
    write_config(project, make_provider_config("gitlab"))
    write_script(bin_dir / "glab", FAKE_MR_GLAB)
    publish_pull_request(origin, 12, {"gh.txt": "gh\n"})
    publish_merge_request(origin, 12, {"gl.txt": "gl\n"})
    pr_branch = "pr/alice/pr-12-feature"
    pr_path = make_pr_worktree(project, 12, pr_branch, "alice:feature")
    git(project.main, "worktree", "remove", str(pr_path))

    # Explicit GitLab config ignores stale GitHub PR #12 for both mr-12 and bare 12.
    added = runner.invoke(cli, ["add", "--remote", "mr-12"])
    assert added.exit_code == ExitCode.OK, added.output
    assert "(merge request !12)" in added.output
    mr_path = project.worktree_path(FORK_MR_BRANCH)
    assert branch_of(mr_path) == FORK_MR_BRANCH

    # Remove the MR worktree/branch and check bare `12` under GitLab config too.
    git(project.main, "worktree", "remove", str(mr_path))
    git(project.main, "branch", "-D", FORK_MR_BRANCH)
    added_bare = runner.invoke(cli, ["add", "--remote", "12"])
    assert added_bare.exit_code == ExitCode.OK, added_bare.output
    assert "(merge request !12)" in added_bare.output
    assert branch_of(mr_path) == FORK_MR_BRANCH

    # Opaque auto-mode also skips the stale GitHub branch when `mr-12` is asked for.
    git(project.main, "worktree", "remove", str(mr_path))
    git(project.main, "branch", "-D", FORK_MR_BRANCH)
    write_config(project, make_config())
    write_script(bin_dir / "gh", f"echo '{GH_NOT_ON_GITHUB}' >&2\nexit 1")
    added_auto = runner.invoke(cli, ["add", "--remote", "mr-12"])
    assert added_auto.exit_code == ExitCode.OK, added_auto.output
    assert "(merge request !12)" in added_auto.output
    assert branch_of(mr_path) == FORK_MR_BRANCH
