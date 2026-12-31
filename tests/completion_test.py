# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Tests for tab completion values, driven through click's completion protocol."""

from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from git_wt import completion, locking
from git_wt.cli import cli
from git_wt.errors import ExitCode
from git_wt.external_clis import git as git_cli
from git_wt.project import Project
from git_wt.shell import COMPLETE_VAR
from git_wt.task import TASK_CONFIG
from tests.conftest import (
    gh_calls,
    git,
    make_agent_worktree,
    make_task,
    make_task_member,
    make_worktree,
    write_config,
    write_files,
)

pytestmark = pytest.mark.usefixtures("in_main")


def answer(runner: CliRunner, shell: str, words: tuple[str, ...], **env: str) -> str:
    """Return what git-wt prints for ``shell`` completing ``git-wt <words>``.

    The last word is the one being completed; pass ``""`` to complete a new word.
    """
    result = runner.invoke(
        cli,
        env={
            COMPLETE_VAR: f"{shell}_complete",
            "COMP_WORDS": " ".join(["git-wt", *words]),
            "COMP_CWORD": str(len(words)),
            **env,
        },
        complete_var=COMPLETE_VAR,
    )
    assert result.exit_code == ExitCode.OK, result.output
    assert result.stderr == ""
    return result.stdout


def complete(runner: CliRunner, *words: str, **env: str) -> list[str]:
    """Return the ``type,value`` lines bash gets for ``git-wt <words>``."""
    return [line for line in answer(runner, "bash", words, **env).splitlines() if line]


def complete_zsh(runner: CliRunner, *words: str) -> list[tuple[str, str]]:
    """Return the ``(value, description)`` pairs zsh gets for ``git-wt <words>``."""
    lines = answer(runner, "zsh", words).splitlines()
    return [(lines[at + 1], lines[at + 2]) for at in range(0, len(lines) - 2, 3)]


def test_names_are_topics_or_full_names_in_order(
    project: Project,
    runner: CliRunner,
) -> None:
    """The user's own worktrees are offered by topic, others by full name, sorted."""
    for branch in ("u/test/feat", "u/test/alpha", "u/alice/x", "release/2.4.0"):
        make_worktree(project, branch)
    expected = ["plain,alpha", "plain,feat", "plain,release/2.4.0", "plain,u/alice/x"]
    assert complete(runner, "remove", "") == expected
    assert complete(runner, "switch", "") == expected


def test_typed_text_picks_the_form(project: Project, runner: CliRunner) -> None:
    """A prefix of the full name completes to the full name."""
    make_worktree(project, "u/test/feat")
    assert complete(runner, "switch", "fe") == ["plain,feat"]
    assert complete(runner, "switch", "u/test/f") == ["plain,u/test/feat"]
    assert complete(runner, "switch", "x") == []


def test_a_single_substring_match_is_offered(
    project: Project,
    runner: CliRunner,
) -> None:
    """With no prefix match, one worktree containing the text is offered by topic."""
    make_worktree(project, "u/test/fix-login")
    make_worktree(project, "u/test/feat")
    assert complete(runner, "switch", "login") == ["plain,fix-login"]


def test_several_substring_matches_offer_nothing(
    project: Project,
    runner: CliRunner,
) -> None:
    """Two worktrees containing the text are ambiguous; nothing is offered."""
    make_worktree(project, "u/test/fix-login")
    make_worktree(project, "u/test/new-login")
    assert complete(runner, "switch", "login") == []


def test_unreachable_worktrees_are_skipped(project: Project, runner: CliRunner) -> None:
    """Worktrees no name resolves to are not offered.

    worktrees/develop goes unoffered: its bare name finds u/test/develop instead.
    """
    make_worktree(project, "u/test/feat")
    make_worktree(project, "u/test/develop")
    make_worktree(project, "develop")
    make_agent_worktree(project, project.root)
    assert complete(runner, "remove", "") == ["plain,develop", "plain,feat"]


@pytest.mark.usefixtures("pr_worktrees")
def test_pull_requests_are_offered_as_pr_numbers(
    project: Project,
    runner: CliRunner,
    pr_gh: Path,
) -> None:
    """PR worktrees go by pr-<N>; a numeric topic goes by its full name."""
    make_worktree(project, "u/test/7")
    make_worktree(project, "u/test/feat")
    assert complete(runner, "switch", "") == [
        "plain,feat",
        "plain,pr-7",
        "plain,pr-8",
        "plain,u/test/7",
    ]
    assert complete(runner, "switch", "pr/") == [
        "plain,pr/alice/pr-7-feature",
        "plain,pr/bob/pr-8-gh-bob-8-head",
    ]
    assert gh_calls(pr_gh) == []


def test_task_worktrees_are_offered_by_topic(
    project: Project,
    runner: CliRunner,
    tmp_path: Path,
) -> None:
    """A task worktree is offered by its topic.

    One with a broken task config stays quiet.
    """
    make_task_member(make_task(tmp_path / "fix-login"), project, "u/test/fix-login")
    broken = make_task(tmp_path / "broken")
    (broken / TASK_CONFIG).write_text("[")
    make_task_member(broken, project, "u/test/broken")
    assert complete(runner, "switch", "") == ["plain,fix-login"]


def test_remove_merged_offers_nothing(project: Project, runner: CliRunner) -> None:
    """``remove --merged`` takes no NAME."""
    make_worktree(project, "u/test/feat")
    assert complete(runner, "remove", "--merged", "") == []


def test_outside_a_project_offers_nothing(
    tmp_path: Path,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Outside a git-wt project there is nothing to offer, and nothing is printed."""
    monkeypatch.chdir(tmp_path)
    assert complete(runner, "switch", "") == []


def test_repository_env_is_ignored(project: Project, runner: CliRunner) -> None:
    """Variables that pin git to another repository don't reach the git calls."""
    make_worktree(project, "u/test/feat")
    pinned = {"GIT_DIR": "/nonexistent", "GIT_INDEX_FILE": "/nonexistent/index"}
    assert complete(runner, "switch", "", **pinned) == ["plain,feat"]


def test_broken_config_offers_full_names(project: Project, runner: CliRunner) -> None:
    """Without a readable naming template, only full names are offered."""
    make_worktree(project, "u/test/feat")
    write_config(project, "[")
    assert complete(runner, "switch", "") == ["plain,u/test/feat"]


def test_unknown_config_keys_stay_quiet(project: Project, runner: CliRunner) -> None:
    """Config warnings are for commands, not for every TAB."""
    make_worktree(project, "u/test/feat")
    write_config(project, 'version = 1\ncolour = "red"\n')
    assert complete(runner, "switch", "") == ["plain,feat"]


def test_unset_identity_offers_full_names(project: Project, runner: CliRunner) -> None:
    """A template that needs an unset user.name falls back to full names."""
    make_worktree(project, "u/test/feat")
    git(project.main, "config", "--unset", "user.name")
    assert complete(runner, "switch", "") == ["plain,u/test/feat"]


def test_missing_git_offers_nothing(
    tmp_path: Path,
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without git on PATH, TAB offers nothing and prints nothing."""
    make_worktree(project, "u/test/feat")
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))
    git_cli.git_path.cache_clear()
    assert complete(runner, "switch", "") == []


def test_completion_never_takes_the_project_lock(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Completing works without the project lock, so it never waits on a command."""

    @contextmanager
    def no_lock(*_args: object, **_kwargs: object) -> Generator[None]:
        pytest.fail("completion took the project lock")
        yield

    make_worktree(project, "u/test/feat")
    monkeypatch.setattr(locking, "project_lock", no_lock)
    assert complete(runner, "switch", "") == ["plain,feat"]


def test_clone_path_completes_directories(runner: CliRunner) -> None:
    """The clone PATH is left to the shell's directory completion; URL gets nothing."""
    assert complete(runner, "clone", "url", "") == ["dir,"]
    assert complete(runner, "clone", "") == []


def test_task_paths_complete_directories(runner: CliRunner) -> None:
    """Task folders and repos are left to the shell's directory completion.

    Click prints each bash completion as ``type,value`` and the shell acts on the type:

    - ``dir,`` -> type ``dir``, empty value: the shell completes directory names.
    - ``plain,feat`` -> type ``plain``, value ``feat``: the shell offers ``feat``.
    """
    assert complete(runner, "task", "new", "") == ["dir,"]
    assert complete(runner, "task", "new", "fix-login", "") == ["dir,"]
    assert complete(runner, "add", "feat", "--task", "") == ["dir,"]


def test_add_offers_nothing(project: Project, runner: CliRunner) -> None:
    """``add`` takes a new name, so TAB offers nothing there."""
    make_worktree(project, "u/test/feat")
    assert complete(runner, "add", "") == []
    assert complete(runner, "add", "fe") == []


@pytest.mark.usefixtures("providers_missing")
def test_zsh_descriptions_are_the_list_rows(
    project: Project,
    runner: CliRunner,
) -> None:
    """Each name's description is its `git-wt list` row: branch and changes."""
    write_files(make_worktree(project, "u/test/feat"), {"new.txt": "x"})
    make_worktree(project, "release/2.4.0")
    described = complete_zsh(runner, "switch", "")
    assert described == [
        ("feat", "u/test/feat      ?1"),
        ("release/2.4.0", "release/2.4.0    clean"),
    ]
    listed = runner.invoke(cli, ["list"]).stdout.splitlines()
    assert described == [tuple(line.split(maxsplit=1)) for line in listed]


def test_zsh_descriptions_without_time_for_status(
    project: Project,
    runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no time to read changes, descriptions hold the branch alone."""
    monkeypatch.setattr(completion, "TAB_BUDGET", 0)
    make_worktree(project, "u/test/feat")
    make_worktree(project, "u/test/fix")
    assert complete_zsh(runner, "switch", "f") == [
        ("feat", "u/test/feat"),
        ("fix", "u/test/fix"),
    ]


@pytest.mark.usefixtures("status_forbidden")
def test_no_status_read_when_nothing_is_listed(
    project: Project,
    runner: CliRunner,
) -> None:
    """Descriptions are only read when the shell will show them as a list.

    A lone match, or matches sharing a longer start, are inserted as text, and bash
    never shows descriptions.
    """
    for topic in ("feat", "fix-login", "fix-logout"):
        make_worktree(project, f"u/test/{topic}")
    assert complete_zsh(runner, "switch", "fe") == [("feat", "_")]
    assert complete_zsh(runner, "switch", "fi") == [
        ("fix-login", "_"),
        ("fix-logout", "_"),
    ]
    assert complete(runner, "switch", "f") == [
        "plain,feat",
        "plain,fix-login",
        "plain,fix-logout",
    ]


def group_paths(group: click.Group, *path: str) -> Iterator[tuple[str, ...]]:
    """Yield the words that reach ``group`` and each group below it."""
    yield path
    ctx = click.Context(group)
    for name in group.list_commands(ctx):
        command = group.get_command(ctx, name)
        if isinstance(command, click.Group):
            yield from group_paths(command, *path, name)


@pytest.mark.parametrize(
    "path",
    list(group_paths(cli)),
    ids=lambda path: "-".join(("git-wt", *path)),
)
def test_zsh_describes_commands_in_full(
    runner: CliRunner,
    path: tuple[str, ...],
) -> None:
    """No subcommand's description is cut short with "..."."""
    described = complete_zsh(runner, *path, "")
    assert described
    assert not [name for name, descr in described if descr.endswith("...")]
