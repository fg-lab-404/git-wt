# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``GitHubProvider``, against a scripted ``gh``."""

import json
import logging
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from git_wt import proc
from git_wt.change_requests import (
    GITHUB,
    ChangeRequestCheckout,
    ChangeRequestNumber,
    ChangeRequestUrl,
)
from git_wt.errors import GitWtError, UnsupportedRemoteError
from git_wt.proc import ProcessResult
from git_wt.providers import (
    ChangeRequestCommits,
    ChangeRequestState,
    ChangeRequestStatus,
    ChangeRequestView,
    ChecksState,
    LookupResult,
    ReviewDecision,
    github,
)
from tests.conftest import GH_FORBIDDEN, GH_NOT_ON_GITHUB, write_script

REPO_HOST = "github.example.com"
REPO_VIEW = json.dumps({"nameWithOwner": "o/r", "url": f"https://{REPO_HOST}/o/r"})
PROVIDER = github.GitHubProvider()


def script_gh(
    bin_dir: Path,
    output: str,
    exit_code: int = 0,
    repo_view: str = REPO_VIEW,
) -> Path:
    """Script the ``gh`` in ``bin_dir``; return the file its GraphQL arguments go to."""
    log = bin_dir.parent / "graphql-args"
    write_script(
        bin_dir / "gh",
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
    """Return the query the scripted ``gh api graphql`` was given."""
    args = log.read_text().splitlines()
    return next(arg for arg in args if arg.startswith("query="))


def commit_nodes(*oids: str) -> dict[str, object]:
    """Return a ``commits`` connection listing ``oids``."""
    return {"nodes": [{"commit": {"oid": oid}} for oid in oids]}


def pull_request_node(
    number: int,
    rollup: str | None = None,
    **fields: object,
) -> dict[str, object]:
    """Return one ``status`` fragment as GitHub's GraphQL API sends it."""
    commit = {"statusCheckRollup": None if rollup is None else {"state": rollup}}
    node: dict[str, object] = {
        "number": number,
        "commits": {"nodes": [{"commit": commit}]},
    }
    node.update(fields)
    return node


def script_graphql(bin_dir: Path, lookups: dict[str, list[dict[str, object]]]) -> None:
    """Make gh answer the batched query with ``lookups`` (alias → nodes)."""
    repository = {alias: {"nodes": nodes} for alias, nodes in lookups.items()}
    script_gh(bin_dir, json.dumps({"data": {"repository": repository}}))


def test_pull_requests_hold_their_head_and_listed_commits(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """Each merged pull request carries its head commit and every listed commit."""
    nodes: list[dict[str, object]] = [
        {"number": 7, "headRefOid": "head7", "commits": commit_nodes("old")},
        {"number": 9, "headRefOid": "head9", "commits": commit_nodes("tip")},
        {"number": "x"},
    ]
    script_graphql(bin_dir, {"b0": nodes, "b1": []})
    assert PROVIDER.merged_change_requests(tmp_path, ["u/a", "u/b"]) == {
        "u/a": [
            ChangeRequestCommits(7, frozenset({"head7", "old"})),
            ChangeRequestCommits(9, frozenset({"head9", "tip"})),
        ],
        "u/b": [],
    }


def test_gh_failures_are_errors(tmp_path: Path, bin_dir: Path) -> None:
    """A failing gh, or output that is not JSON, is reported."""
    script_gh(bin_dir, "", exit_code=1)
    with pytest.raises(GitWtError, match=r"^gh api graphql failed \(exit 1\)$"):
        PROVIDER.merged_change_requests(tmp_path, ["b"])
    script_gh(bin_dir, "nope")
    with pytest.raises(GitWtError, match="unexpected output"):
        PROVIDER.merged_change_requests(tmp_path, ["b"])


def test_gh_failure_gives_its_first_error_line(
    tmp_path: Path,
    bin_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The error is gh's first stderr line; the command and the rest go to the log."""
    write_script(bin_dir / "gh", "printf 'gh: no remote\\nsee the docs\\n' >&2\nexit 1")
    caplog.set_level(logging.WARNING, logger="git_wt")
    with pytest.raises(GitWtError) as caught:
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])
    assert str(caught.value) == "no remote"
    assert "gh repo view failed (exit 1)" in caplog.text
    assert "see the docs" in caplog.text


def test_remote_off_github_is_its_own_error(tmp_path: Path, bin_dir: Path) -> None:
    """A repository with no remote on a GitHub host gh knows says so by type."""
    write_script(bin_dir / "gh", f"echo '{GH_NOT_ON_GITHUB}' >&2\nexit 1")
    with pytest.raises(UnsupportedRemoteError, match="known GitHub host"):
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])


@pytest.mark.parametrize(
    "lookup",
    [
        lambda cwd, limit: PROVIDER.change_request_statuses_for_branches(
            cwd,
            ["u/a"],
            timeout=limit,
        ),
        lambda cwd, limit: PROVIDER.pull_request_statuses(cwd, [1], timeout=limit),
        lambda cwd, limit: PROVIDER.change_requests_for_checkouts(
            cwd,
            [
                ChangeRequestCheckout(
                    "pr/a/pr-1-x",
                    ChangeRequestUrl(GITHUB, REPO_HOST, "o/r", 1),
                    "a:x",
                ),
            ],
            timeout=limit,
        ),
    ],
    ids=["by-branch", "by-number", "by-checkout"],
)
def test_both_gh_calls_share_the_time_limit(
    tmp_path: Path,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    lookup: Callable[[Path, float], object],
) -> None:
    """The GraphQL call gets only the time that ``gh repo view`` left."""
    script_gh(bin_dir, '{"data": {"repository": {}}}')
    timeouts: list[float | None] = []
    real_run = proc.run

    def run(
        argv: Sequence[str],
        *,
        cwd: Path,
        timeout: float | None = None,
    ) -> ProcessResult:
        timeouts.append(timeout)
        return real_run(argv, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(proc, "run", run)
    limit = 5.0
    lookup(tmp_path, limit)
    first, second = timeouts
    assert first == limit
    assert second is not None
    assert 0 < second < limit


def test_auth_required_shows_the_fix(tmp_path: Path, bin_dir: Path) -> None:
    """Exit status 4 from gh (authentication required) becomes the login hint."""
    script_gh(bin_dir, "", exit_code=4)
    with pytest.raises(GitWtError, match="gh auth login"):
        PROVIDER.merged_change_requests(tmp_path, ["b"])


def test_rejected_token_shows_the_fix(tmp_path: Path, bin_dir: Path) -> None:
    """A token GitHub rejects (HTTP 401) also becomes the login hint."""
    write_script(bin_dir / "gh", "echo 'gh: Bad credentials (HTTP 401)' >&2\nexit 1")
    with pytest.raises(GitWtError) as caught:
        PROVIDER.merged_change_requests(tmp_path, ["b"])
    assert str(caught.value) == "GitHub rejected gh's token; run: gh auth login"


@pytest.mark.usefixtures("gh_missing")
def test_missing_gh_is_an_error(tmp_path: Path) -> None:
    """Without gh on PATH, the provider says it is not installed."""
    with pytest.raises(GitWtError, match="gh is not installed"):
        PROVIDER.merged_change_requests(tmp_path, ["b"])


PR_URL = "https://github.com/o/r/pull/42"


def test_pull_request_statuses_for_branches_maps_each_branch(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """Each branch with a pull request gets its normalized state, review, and checks."""
    node = pull_request_node(
        42,
        "SUCCESS",
        url=PR_URL,
        state="OPEN",
        isDraft=True,
        reviewDecision="APPROVED",
    )
    script_graphql(bin_dir, {"b0": [node], "b1": []})
    assert PROVIDER.change_request_statuses_for_branches(
        tmp_path,
        ["u/a", "u/b"],
    ).found == {
        "u/a": ChangeRequestStatus(
            number=42,
            url=PR_URL,
            state=ChangeRequestState.OPEN,
            draft=True,
            review=ReviewDecision.APPROVED,
            checks=ChecksState.PASSING,
        ),
    }


@pytest.mark.parametrize(
    "repo_view",
    [
        "nope",
        '{"nameWithOwner": "o", "url": "https://github.example.com/o"}',
        '{"nameWithOwner": "o/r"}',
    ],
)
def test_unexpected_repo_view_output(
    tmp_path: Path,
    bin_dir: Path,
    repo_view: str,
) -> None:
    """A repository gh cannot name, with its host, is reported before any query."""
    log = script_gh(bin_dir, "{}", repo_view=repo_view)
    with pytest.raises(GitWtError, match="gh repo view printed unexpected output"):
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])
    assert not log.exists()


def test_pull_request_statuses_for_branches_sends_one_query(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """Every branch goes into one GraphQL request to the repository's host."""
    log = script_gh(bin_dir, '{"data": {"repository": {}}}')
    assert (
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/x", "123"]).found
        == {}
    )
    args = log.read_text().splitlines()
    assert args[:4] == ["api", "graphql", "--hostname", REPO_HOST]
    assert args[4:8] == ["-f", "owner=o", "-f", "name=r"]
    assert args[-4:] == ["-f", "b0=u/x", "-f", "b1=123"]
    query = graphql_query(log)
    assert "b0: pullRequests(headRefName: $b0, first: 1," in query
    assert "b1: pullRequests(headRefName: $b1, first: 1," in query


def test_merged_pull_requests_ask_for_the_newest(tmp_path: Path, bin_dir: Path) -> None:
    """Merged pull requests come newest first, as ``gh pr list`` gives them."""
    log = script_gh(bin_dir, '{"data": {"repository": {}}}')
    assert PROVIDER.merged_change_requests(tmp_path, ["u/x"]) == {"u/x": []}
    query = graphql_query(log)
    assert f"states: [MERGED], first: 30, {github.QUERY_ORDER_NEWEST_FIRST})" in query


@pytest.mark.usefixtures("gh_missing")
def test_no_branches_means_no_gh_call(tmp_path: Path) -> None:
    """Without branches or numbers there is nothing to ask, so gh is never run."""
    assert PROVIDER.change_request_statuses_for_branches(tmp_path, []) == LookupResult(
        {},
    )
    assert PROVIDER.merged_change_requests(tmp_path, []) == {}
    assert PROVIDER.pull_requests_by_number(tmp_path, []) == {}
    assert PROVIDER.pull_request_statuses(tmp_path, []) == LookupResult({})


def test_pull_request_statuses_map_each_number(tmp_path: Path, bin_dir: Path) -> None:
    """Each number GitHub resolves gets its status; the others are left out."""
    response = {"data": {"repository": {"n0": pull_request_node(42), "n1": None}}}
    log = script_gh(bin_dir, json.dumps(response))
    assert PROVIDER.pull_request_statuses(tmp_path, [42, 43]).found.keys() == {42}
    assert "statusCheckRollup { state }" in graphql_query(log)


def test_pull_request_statuses_for_branches_skips_bad_nodes(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """A node without a numeric number is skipped; missing fields stay defaults."""
    script_graphql(bin_dir, {"b0": [{"number": "x"}], "b1": [{"number": 1}]})
    assert PROVIDER.change_request_statuses_for_branches(
        tmp_path,
        ["u/a", "u/b"],
    ).found == {
        "u/b": ChangeRequestStatus(
            number=1,
            url="",
            state=ChangeRequestState.UNKNOWN,
            draft=False,
            review=ReviewDecision.NONE,
            checks=ChecksState.NONE,
        ),
    }


@pytest.mark.parametrize("output", ["nope", '{"data": null}'])
def test_pull_request_statuses_for_branches_unexpected_output(
    tmp_path: Path,
    bin_dir: Path,
    output: str,
) -> None:
    """Output that is not JSON, or has no repository, is reported without it."""
    script_gh(bin_dir, output)
    with pytest.raises(GitWtError, match="gh api graphql") as caught:
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])
    assert output not in str(caught.value)


@pytest.mark.parametrize(
    ("rollup", "checks"),
    [
        (None, ChecksState.NONE),
        ("SUCCESS", ChecksState.PASSING),
        ("PENDING", ChecksState.PENDING),
        ("EXPECTED", ChecksState.PENDING),
        ("FAILURE", ChecksState.FAILING),
        ("ERROR", ChecksState.FAILING),
    ],
)
def test_checks_follow_the_combined_state(
    tmp_path: Path,
    bin_dir: Path,
    rollup: str | None,
    checks: ChecksState,
) -> None:
    """GitHub's combined check state of the head commit becomes the checks mark."""
    script_graphql(bin_dir, {"b0": [pull_request_node(1, rollup)]})
    assert (
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])
        .found["u/a"]
        .checks
        == checks
    )


def test_is_available() -> None:
    """A gh on PATH counts as available."""
    assert PROVIDER.is_available()


@pytest.mark.usefixtures("gh_missing")
def test_not_available() -> None:
    """Without gh on PATH, it counts as missing."""
    assert not PROVIDER.is_available()


FORK_VIEW = {
    "number": 7,
    "url": "https://github.com/o/r/pull/7",
    "author": {"login": "alice"},
    "headRefName": "feature",
    "headRepositoryOwner": {"login": "alice"},
    "isCrossRepository": True,
}


def test_view_pull_request_from_a_fork(tmp_path: Path, bin_dir: Path) -> None:
    """Gh's view of a fork's pull request is kept as reported."""
    script_gh(bin_dir, json.dumps(FORK_VIEW))
    info = PROVIDER.view_change_request(tmp_path, ChangeRequestNumber(7))
    assert info == ChangeRequestView(
        number=7,
        url="https://github.com/o/r/pull/7",
        author="alice",
        head_ref="feature",
        head_owner="alice",
        from_fork=True,
    )


def test_view_pull_request_from_the_repository(tmp_path: Path, bin_dir: Path) -> None:
    """A same-repo pull request is not from a fork; a missing author stays empty."""
    view = {
        **FORK_VIEW,
        "author": None,
        "headRefName": "gh/bob/8/head",
        "headRepositoryOwner": {"login": "o"},
        "isCrossRepository": False,
    }
    script_gh(bin_dir, json.dumps(view))
    info = PROVIDER.view_change_request(tmp_path, ChangeRequestNumber(8))
    assert not info.from_fork
    assert (info.author, info.head_owner) == ("", "o")


@pytest.mark.parametrize("output", ["nope", '{"number": "7"}', '{"number": 7}'])
def test_view_pull_request_unexpected_output(
    tmp_path: Path,
    bin_dir: Path,
    output: str,
) -> None:
    """Output without a number, URL, and head branch is reported."""
    script_gh(bin_dir, output)
    with pytest.raises(GitWtError, match="gh pr view printed unexpected output"):
        PROVIDER.view_change_request(tmp_path, ChangeRequestNumber(7))


def test_checkout_pull_request_runs_in_the_worktree(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """The checkout runs gh in the worktree, for the number and the new branch."""
    log = tmp_path / "args"
    write_script(bin_dir / "gh", f'printf "%s\\n" "$PWD" "$@" > "{log}"')
    PROVIDER.checkout_change_request(tmp_path, 7, "pr/a/pr-7-x")
    cwd, *args = log.read_text().splitlines()
    assert Path(cwd).resolve() == tmp_path.resolve()
    assert args == ["pr", "checkout", "7", "--branch", "pr/a/pr-7-x"]


def test_checkout_pull_request_turns_submodule_recursion_off(
    tmp_path: Path,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``submodule.recurse=false`` goes after the git config already in the env."""
    log = tmp_path / "config"
    script = f'git config --get-regexp "^(core|submodule)" > "{log}"'
    write_script(bin_dir / "gh", script)
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.abbrev")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "12")
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'submodule.recurse'='true'")
    PROVIDER.checkout_change_request(tmp_path, 7, "b")
    assert log.read_text().splitlines() == [
        "core.abbrev 12",
        "submodule.recurse true",
        "submodule.recurse false",
    ]


def test_checkout_pull_request_failure(tmp_path: Path, bin_dir: Path) -> None:
    """A failing gh pr checkout is an error with its exit status."""
    write_script(bin_dir / "gh", "exit 3")
    with pytest.raises(GitWtError, match=r"gh pr checkout failed \(exit 3\)"):
        PROVIDER.checkout_change_request(tmp_path, 7, "b")


def test_pull_requests_by_number_send_one_query(tmp_path: Path, bin_dir: Path) -> None:
    """Every number goes into one GraphQL request, as a typed Int variable."""
    log = script_gh(bin_dir, '{"data": {"repository": {}}}')
    assert PROVIDER.pull_requests_by_number(tmp_path, [7, 9]) == {}
    args = log.read_text().splitlines()
    assert args[:4] == ["api", "graphql", "--hostname", REPO_HOST]
    assert args[-4:] == ["-F", "n0=7", "-F", "n1=9"]
    query = graphql_query(log)
    assert "$n0: Int!, $n1: Int!" in query
    assert "n0: pullRequest(number: $n0) { ...pr }" in query
    assert "timelineItems(itemTypes: [CLOSED_EVENT], last: 1)" in query


def number_node(number: int, state: str, closer: str | None) -> dict[str, object]:
    """Return one by-number ``pr`` node as GitHub's GraphQL API sends it."""
    closings = [] if closer is None else [{"closer": {"__typename": closer}}]
    return {
        "number": number,
        "url": f"https://github.com/o/r/pull/{number}",
        "state": state,
        "headRefOid": f"head{number}",
        "commits": commit_nodes(f"c{number}"),
        "timelineItems": {"nodes": closings},
    }


def test_pull_requests_by_number_tell_how_they_ended(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """A PR landed when it merged or a commit closed it; a missing one is left out."""
    repository = {
        "n0": number_node(1, "MERGED", None),
        "n1": number_node(2, "CLOSED", "Commit"),
        "n2": number_node(3, "CLOSED", None),
        "n3": None,
    }
    script_gh(bin_dir, json.dumps({"data": {"repository": repository}}))
    found = PROVIDER.pull_requests_by_number(tmp_path, [1, 2, 3, 4])
    assert sorted(found) == [1, 2, 3]
    assert [found[number].landed for number in (1, 2, 3)] == [True, True, False]
    assert found[1].commits == frozenset({"head1", "c1"})
    assert found[3].url == "https://github.com/o/r/pull/3"


def test_pull_requests_by_number_skip_a_number_github_cannot_resolve(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """An unknown number makes gh exit 1; the other numbers still come back."""
    response = {
        "data": {"repository": {"n0": number_node(1, "MERGED", None), "n1": None}},
        "errors": [{"type": "NOT_FOUND", "path": ["repository", "n1"]}],
    }
    script_gh(bin_dir, json.dumps(response), exit_code=1)
    assert sorted(PROVIDER.pull_requests_by_number(tmp_path, [1, 2])) == [1]


def test_pull_requests_by_number_failure(tmp_path: Path, bin_dir: Path) -> None:
    """A failing gh with no repository in its output is an error with gh's message."""
    write_script(
        bin_dir / "gh",
        f"""if [ "$1 $2" = "repo view" ]; then
    echo '{REPO_VIEW}'
    exit 0
fi
echo 'gh: Bad credentials' >&2
exit 1""",
    )
    with pytest.raises(GitWtError, match=r"^Bad credentials$"):
        PROVIDER.pull_requests_by_number(tmp_path, [1])


def alias_error(alias: str) -> dict[str, object]:
    """Return a GraphQL FORBIDDEN error on a field under ``alias``."""
    path = ["repository", alias, "commits", "nodes", 0, "commit", "statusCheckRollup"]
    return {"type": "FORBIDDEN", "path": path, "message": GH_FORBIDDEN}


def test_an_error_on_one_number_leaves_it_unknown(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """A number with an error is unknown; one GitHub finds nothing at is left out."""
    response = {
        "data": {
            "repository": {
                "n0": pull_request_node(1),
                "n1": pull_request_node(2),
                "n2": None,
            },
        },
        "errors": [
            alias_error("n1"),
            {"type": "NOT_FOUND", "path": ["repository", "n2"]},
        ],
    }
    script_gh(bin_dir, json.dumps(response), exit_code=1)
    found = PROVIDER.pull_request_statuses(tmp_path, [1, 2, 3])
    assert found.found.keys() == {1}
    assert found.unknown == {2}
    assert found.problem == GH_FORBIDDEN
    with pytest.raises(GitWtError, match=f"^{GH_FORBIDDEN}$"):
        PROVIDER.pull_requests_by_number(tmp_path, [1, 2, 3])


def test_an_error_on_one_branch_leaves_it_unknown(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """Newest pull requests: a branch with an error is unknown, the others found."""
    response = {
        "data": {
            "repository": {
                "b0": {"nodes": [pull_request_node(1)]},
                "b1": {"nodes": [pull_request_node(2)]},
            },
        },
        "errors": [alias_error("b1")],
    }
    script_gh(bin_dir, json.dumps(response), exit_code=1)
    found = PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a", "u/b"])
    assert found.found.keys() == {"u/a"}
    assert found.unknown == {"u/b"}
    with pytest.raises(GitWtError, match=f"^{GH_FORBIDDEN}$"):
        PROVIDER.merged_change_requests(tmp_path, ["u/a", "u/b"])


def test_an_error_naming_no_alias_fails_the_lookup(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """A response gh exits 1 for, with an error on no alias, fails, data or not."""
    response = {
        "data": {"repository": {"b0": {"nodes": []}}},
        "errors": [{"message": GH_FORBIDDEN}],
    }
    script_gh(bin_dir, json.dumps(response), exit_code=1)
    with pytest.raises(GitWtError, match=r"gh api graphql failed \(exit 1\)"):
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])


def test_exit_zero_graphql_errors_are_handled_consistently(
    tmp_path: Path,
    bin_dir: Path,
) -> None:
    """Exit-0 GraphQL errors mark partial aliases unknown, skip NOT_FOUND, or raise."""
    partial = {
        "data": {
            "repository": {
                "n0": pull_request_node(1),
                "n1": pull_request_node(2),
                "n2": None,
            },
        },
        "errors": [
            alias_error("n1"),
            {"type": "NOT_FOUND", "path": ["repository", "n2"]},
        ],
    }
    script_gh(bin_dir, json.dumps(partial), exit_code=0)
    result = PROVIDER.pull_request_statuses(tmp_path, [1, 2, 3])
    assert result.found.keys() == {1}
    assert result.unknown == {2}
    assert result.problem == GH_FORBIDDEN

    global_err = {
        "data": {"repository": {}},
        "errors": [{"type": "FORBIDDEN", "message": GH_FORBIDDEN}],
    }
    script_gh(bin_dir, json.dumps(global_err), exit_code=0)
    with pytest.raises(GitWtError, match=f"^{GH_FORBIDDEN}$"):
        PROVIDER.change_request_statuses_for_branches(tmp_path, ["u/a"])
