# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for ``git-wt list``."""

import shutil
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from git_wt import change_requests, console
from git_wt.cli import cli
from git_wt.commands import list_cmd
from git_wt.errors import ExitCode
from git_wt.external_clis.git import branch_config_key
from git_wt.project import Project
from git_wt.task import TASK_CONFIG
from tests.conftest import (
    FORK_PR_BRANCH,
    GH_FORBIDDEN,
    GH_NOT_ON_GITHUB,
    GLAB_NOT_ON_GITLAB,
    git,
    make_agent_worktree,
    make_task,
    make_task_member,
    make_worktree,
    write_config,
    write_files,
    write_script,
)

# Answers the batched pull request query with one canned pull request per branch;
# a branch ending in /forbidden gets an error. With FAKE_GH_NUMBERS_FAIL, lookups by
# number fail.
FAKE_GH = """[ -n "${FAKE_GH_LOG:-}" ] && echo "$*" >> "$FAKE_GH_LOG"
[ -n "${FAKE_GH_EXIT:-}" ] && { echo "gh: lookup failed" >&2; exit "$FAKE_GH_EXIT"; }
if [ -n "${FAKE_GH_NUMBERS_FAIL:-}" ]; then
    case "$*" in *" n0="*) echo "gh: numbers failed" >&2; exit 1 ;; esac
fi
if [ "$1 $2" = "repo view" ]; then
    echo '{"nameWithOwner": "o/r", "url": "https://github.com/o/r"}'
    exit 0
fi
[ "$1 $2" = "api graphql" ] || { echo "unexpected gh call: $*" >&2; exit 1; }
node() {
    printf '{"number": %s, "url": "https://github.com/o/r/pull/%s", ' "$1" "$1"
    printf '"state": "%s", "isDraft": %s, "reviewDecision": %s, ' "$2" "$3" "$4"
    printf '"commits": {"nodes": [{"commit": {"statusCheckRollup": %s}}]}}' "$5"
}
printf '{"data": {"repository": {'
sep=""
while [ $# -gt 0 ]; do
    case "$1=$2" in
        -f=b[0-9]*=*)
            printf '%s"%s": {"nodes": [' "$sep" "${2%%=*}"
            case "${2#*=}" in
                */open) node 41 OPEN false '"APPROVED"' '{"state": "SUCCESS"}' ;;
                */draft) node 42 OPEN true null '{"state": "PENDING"}' ;;
                */merged) node 43 MERGED false '"APPROVED"' '{"state": "FAILURE"}' ;;
                */closed) node 44 CLOSED false null null ;;
                */forbidden) failed="${2%%=*}" ;;
            esac
            printf ']}'
            sep=","
            ;;
    esac
    shift
done
printf '}}'
if [ -n "${failed:-}" ]; then
    printf ', "errors": [{"type": "FORBIDDEN", "path": ["repository", "%s"], ' "$failed"
    printf '"message": "Resource not accessible by integration"}]}'
    exit 1
fi
printf '}'
"""

SLOW_GH_SECONDS = 5

pytestmark = pytest.mark.usefixtures("in_main")


@pytest.fixture
def gh_log(bin_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put the scripted ``gh`` first on PATH; return the file that logs its calls."""
    write_script(bin_dir / "gh", FAKE_GH)
    log = tmp_path / "gh-calls"
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    return log


def rows(output: str) -> list[list[str]]:
    """Split each printed row into its cells."""
    return [line.split(maxsplit=3) for line in output.splitlines()]


def names_and_prs(output: str) -> list[list[str]]:
    """Return each printed row's name and pull request cells."""
    return [cells[0:1] + cells[3:] for cells in rows(output)]


def test_list_empty(runner: CliRunner) -> None:
    """With no worktrees the add hint is printed."""
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert result.output.strip() == "No worktrees. Create one with: git-wt add <name>"


@pytest.mark.usefixtures("providers_missing")
def test_list_shows_name_branch_and_changes(
    project: Project,
    runner: CliRunner,
) -> None:
    """Rows hold the name to type, the branch, and changes, sorted by name."""
    write_files(make_worktree(project, "u/test/feat"), {"new.txt": "x"})
    make_worktree(project, "release/2.4.0")
    make_worktree(project, "u/alice/x")
    make_agent_worktree(project, project.root)
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert result.stdout.splitlines() == [
        "agent-worktrees/wt    (detached)       clean",
        "feat                  u/test/feat      ?1",
        "release/2.4.0         release/2.4.0    clean",
        "u/alice/x             u/alice/x        clean",
    ]
    assert result.stderr == ""


@pytest.mark.usefixtures("providers_missing")
def test_list_survives_a_broken_config(project: Project, runner: CliRunner) -> None:
    """Without a readable naming template, rows show full names and a warning."""
    make_worktree(project, "u/test/feat")
    write_config(project, "[")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert rows(result.stdout) == [["u/test/feat", "u/test/feat", "clean"]]
    assert "invalid TOML" in result.stderr


@pytest.mark.usefixtures("providers_missing")
def test_list_shows_task_worktrees_under_tasks(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """Task worktrees follow under Tasks: the name switch takes, then the path."""
    make_worktree(project, "u/test/feat")
    login = make_task_member(
        make_task(tmp_path / "fix-login"),
        project,
        "u/test/fix-login",
    )
    bar = make_task_member(make_task(tmp_path / "bar"), project, "u/test/foo")
    write_files(bar, {"new.txt": "x"})
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert [line.split() for line in result.stdout.splitlines()] == [
        ["feat", "u/test/feat", "clean"],
        [],
        ["Tasks"],
        ["fix-login", console.tilde_path(login.resolve()), "u/test/fix-login", "clean"],
        ["foo", console.tilde_path(bar.resolve()), "u/test/foo", "?1"],
    ]


@pytest.mark.usefixtures("providers_missing")
def test_list_shows_only_tasks_when_every_worktree_is_in_one(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """With no other worktree, the Tasks section comes first."""
    member = make_task_member(
        make_task(tmp_path / "fix-login"),
        project,
        "u/test/fix-login",
    )
    git(member, "switch", "-q", "-c", "experiment")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert [line.split() for line in result.stdout.splitlines()] == [
        ["Tasks"],
        ["experiment", console.tilde_path(member.resolve()), "experiment", "clean"],
    ]


@pytest.mark.usefixtures("providers_missing")
def test_list_reports_a_broken_task_config_once(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A worktree whose task config is broken is listed as outside any task."""
    folder = make_task(tmp_path / "broken")
    member = make_task_member(folder, project, "u/test/broken")
    (folder / TASK_CONFIG).write_text("[")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert rows(result.stdout) == [[str(member.resolve()), "u/test/broken", "clean"]]
    assert result.stderr.count("invalid TOML") == 1


@pytest.mark.usefixtures("providers_missing")
def test_list_marks_missing_worktrees(project: Project, runner: CliRunner) -> None:
    """A worktree whose directory is gone reads missing."""
    shutil.rmtree(make_worktree(project, "u/test/feat"))
    result = runner.invoke(cli, ["list"])
    assert rows(result.stdout) == [["feat", "u/test/feat", "missing"]]


def test_list_shows_pull_requests(
    project: Project,
    runner: CliRunner,
    gh_log: Path,
) -> None:
    """Each branch shows its newest pull request: state, then checks and review."""
    for topic in ("open", "draft", "merged", "closed", "none"):
        make_worktree(project, f"u/test/{topic}")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert names_and_prs(result.stdout) == [
        ["closed", "#44 closed"],
        ["draft", "#42 draft ●"],
        ["merged", "#43 merged"],
        ["none", "local"],
        ["open", "#41 open ✓ approved"],
    ]
    assert "\x1b" not in result.stdout
    assert result.stderr == ""
    calls = gh_log.read_text().splitlines()
    assert sum(call.startswith("api graphql ") for call in calls) == 1


@pytest.mark.usefixtures("gh_log")
def test_list_tells_pushed_branches_from_local_ones(
    project: Project,
    runner: CliRunner,
) -> None:
    """A branch with no pull request reads pushed when a remote has it, else local."""
    make_worktree(project, "u/test/none")
    make_worktree(project, "u/test/pushed")
    git(project.main, "push", "-q", "origin", "u/test/pushed")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert names_and_prs(result.stdout) == [
        ["none", "local"],
        ["pushed", "pushed"],
    ]


@pytest.mark.usefixtures("pr_worktrees")
def test_list_shows_the_pull_request_a_worktree_holds(
    project: Project,
    runner: CliRunner,
    pr_gh: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pull request worktrees are looked up by number, plain branches by name."""
    monkeypatch.setenv("FAKE_GH_STATE", "MERGED")
    make_worktree(project, "u/test/plain")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert names_and_prs(result.stdout) == [
        ["plain", "local"],
        ["pr-7", "#7 merged"],
        ["pr-8", "#8 merged"],
    ]
    calls = pr_gh.read_text()
    assert "-f b0=u/test/plain" in calls
    assert "b1=" not in calls
    assert "-F n0=7 -F n1=8" in calls


@pytest.mark.usefixtures("pr_worktrees", "pr_gh")
def test_list_marks_a_pull_request_found_under_another_url_unknown(
    project: Project,
    runner: CliRunner,
) -> None:
    """A number gh resolves in a repository other than the recorded one is unknown."""
    key = branch_config_key(FORK_PR_BRANCH, change_requests.URL_KEY)
    git(project.main, "config", key, "https://github.com/other/r/pull/7")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert names_and_prs(result.stdout) == [
        ["pr-7", "unknown"],
        ["pr-8", "#8 open"],
    ]


@pytest.mark.usefixtures("gh_log")
def test_list_marks_a_branch_gh_cannot_look_up_unknown(
    project: Project,
    runner: CliRunner,
) -> None:
    """A branch whose lookup has an error reads unknown; the others still show."""
    for topic in ("open", "forbidden"):
        make_worktree(project, f"u/test/{topic}")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert names_and_prs(result.stdout) == [
        ["forbidden", "unknown"],
        ["open", "#41 open ✓ approved"],
    ]
    assert result.stderr == f"{console.WARNING} pull requests unknown: {GH_FORBIDDEN}\n"


@pytest.mark.usefixtures("pr_worktrees", "gh_log")
def test_list_keeps_one_lookup_when_the_other_fails(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the lookup by number fails, branches looked up by name still show."""
    monkeypatch.setenv("FAKE_GH_NUMBERS_FAIL", "1")
    make_worktree(project, "u/test/open")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert names_and_prs(result.stdout) == [
        ["open", "#41 open ✓ approved"],
        ["pr-7", "unknown"],
        ["pr-8", "unknown"],
    ]
    assert result.stderr == f"{console.WARNING} pull requests unknown: numbers failed\n"


@pytest.mark.usefixtures("gh_log")
def test_list_links_pull_requests_on_a_terminal(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On a terminal, the pull request number links to it."""
    monkeypatch.setattr(console, "stdout_is_terminal", lambda: True)
    make_worktree(project, "u/test/open")
    result = runner.invoke(cli, ["list"])
    link = "\x1b]8;;https://github.com/o/r/pull/41\x1b\\#41\x1b]8;;\x1b\\"
    assert f"{link} open" in result.stdout


@pytest.mark.usefixtures("gh_log")
@pytest.mark.parametrize(
    ("exit_code", "message"),
    [("1", "lookup failed"), ("4", "gh is not authenticated; run: gh auth login")],
)
def test_list_warns_once_about_a_failed_lookup(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    exit_code: str,
    message: str,
) -> None:
    """A failed lookup marks its rows unknown and warns why in one line."""
    monkeypatch.setenv("FAKE_GH_EXIT", exit_code)
    make_worktree(project, "u/test/open")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert rows(result.stdout) == [["open", "u/test/open", "clean", "unknown"]]
    assert result.stderr == f"{console.WARNING} pull requests unknown: {message}\n"


def test_list_is_quiet_when_no_remote_is_on_github(
    project: Project,
    runner: CliRunner,
    bin_dir: Path,
) -> None:
    """A repository hosted off any known provider has no PR/MR column or warning."""
    write_script(bin_dir / "gh", f"echo '{GH_NOT_ON_GITHUB}' >&2\nexit 1")
    write_script(bin_dir / "glab", f"echo '{GLAB_NOT_ON_GITLAB}' >&2\nexit 1")
    make_worktree(project, "u/test/open")
    result = runner.invoke(cli, ["list"])
    assert result.exit_code == ExitCode.OK, result.output
    assert rows(result.stdout) == [["open", "u/test/open", "clean"]]
    assert result.stderr == ""


def test_list_asks_gh_nothing_without_branches_or_remotes(
    project: Project,
    runner: CliRunner,
    gh_log: Path,
) -> None:
    """Without a branch or a remote there is nothing to look up, so gh never runs."""
    make_agent_worktree(project, project.root)
    assert runner.invoke(cli, ["list"]).exit_code == ExitCode.OK
    make_worktree(project, "u/test/open")
    git(project.main, "remote", "remove", "origin")
    assert runner.invoke(cli, ["list"]).exit_code == ExitCode.OK
    assert not gh_log.exists()


def test_list_gives_up_on_a_slow_lookup(
    project: Project,
    runner: CliRunner,
    bin_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A lookup that outlasts its time limit marks its rows unknown and says so."""
    write_script(bin_dir / "gh", f"exec sleep {SLOW_GH_SECONDS}")
    monkeypatch.setattr(list_cmd, "PR_TIMEOUT", 0.3)
    make_worktree(project, "u/test/open")
    started = time.monotonic()
    result = runner.invoke(cli, ["list"])
    assert time.monotonic() - started < SLOW_GH_SECONDS
    assert rows(result.stdout) == [["open", "u/test/open", "clean", "unknown"]]
    assert "pull requests unknown: gh did not answer within 0.3s" in result.stderr
