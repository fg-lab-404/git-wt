# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt clone``: clone a repository into the git-wt layout."""

import shutil
from pathlib import Path, PurePosixPath

import click
from click.shell_completion import CompletionItem

from git_wt import agents, console, shell
from git_wt.agents.claude_code import (
    WORKTREEINCLUDE,
    has_worktreeinclude,
    worktreeinclude_hint,
)
from git_wt.config import DEFAULT_CONFIG
from git_wt.errors import GitError, GitWtError
from git_wt.external_clis import git
from git_wt.log import logger
from git_wt.project import Project


def repo_name(url: str) -> str:
    """Derive the directory name ``git clone`` would use for ``url``."""
    # "git@github.com:user/repo.git" -> "repo"; "https://host/user/repo" -> "repo";
    # "/srv/repo/.git" -> "repo"
    path = PurePosixPath(url.replace(":", "/"))
    if path.name == ".git":
        path = path.parent
    name = path.name.removesuffix(".git")
    if not name or name in {".", ".."}:
        msg = f"cannot derive a directory name from {url!r}; pass <path> explicitly"
        raise GitWtError(msg)
    return name


def _complete_path(
    _ctx: click.Context,
    _param: click.Parameter,
    incomplete: str,
) -> list[CompletionItem]:
    """Let the shell complete PATH as a directory."""
    return [CompletionItem(incomplete, type="dir")]


# git-wt clone <url> [<path>]
#   Clones <url> into <path>/main and creates <path>/worktrees. Writes
#   <path>/git-wt.toml unless the repository commits tooling/git-wt.toml.
#   <path> defaults to ./<repo-name>. As with git clone, it must be missing or an
#   empty directory.
@click.command("clone")
@click.argument("url")
@click.argument(
    "path",
    required=False,
    type=click.Path(path_type=Path),
    shell_complete=_complete_path,
)
def cli(url: str, path: Path | None) -> None:
    """Clone URL into the git-wt layout at PATH.

    PATH defaults to ./<repo-name>. It must be missing or an empty directory.
    """
    root = (path if path is not None else Path(repo_name(url))).resolve()
    if root.exists() and not (root.is_dir() and not any(root.iterdir())):
        msg = (
            f"{root} already exists and is not an empty directory. "
            "Choose a different path or remove it first."
        )
        raise GitWtError(msg)
    project = Project(root)
    created_top: Path | None = None
    for candidate in (root, *root.parents):
        if candidate.exists():
            break
        created_top = candidate
    root.mkdir(parents=True, exist_ok=True)
    logger.info("cloning %s into %s", url, project.main)
    try:
        git.clone(url, project.main)
    except BaseException:
        # An empty PATH that was already there stays; only the clone goes.
        shutil.rmtree(created_top or project.main, ignore_errors=True)
        raise
    console.ok(f"Cloned into {console.tilde_path(project.main)}")
    project.worktrees_dir.mkdir()
    console.ok(f"Created {console.tilde_path(project.worktrees_dir)}")
    if git.supports_relative_worktrees():
        git.config_set(project.main, "worktree.useRelativePaths", "true")
    project.record_root()
    if git.origin_head(project.main) is None:
        try:
            git.remote_set_head_auto(project.main)
        except GitError as exc:
            console.warn(f"origin/HEAD is not set ({exc}); {git.SET_HEAD_HINT}")
    _ensure_config(project)
    if has_worktreeinclude(project.main):
        console.note(f"{WORKTREEINCLUDE} found; {worktreeinclude_hint(project)}")
    _print_next_steps(project)


def _ensure_config(project: Project) -> None:
    """Keep a committed config, or write the shipped default to the project root."""
    existing = project.config_path()
    if existing is not None:
        logger.info("using the committed config %s", existing)
        console.ok(f"Found existing {console.tilde_path(existing)}")
        return
    local = project.local_config_path
    shutil.copyfile(DEFAULT_CONFIG, local)
    logger.info("wrote the default config to %s", local)
    console.ok(f"Wrote {console.tilde_path(local)}")


def _print_next_steps(project: Project) -> None:
    """Print the commands to run next; the shell integration moves into main/."""
    console.echo()
    if not shell.request_cd(project.main):
        console.echo(f"  cd {console.shell_path(project.main)}")
    for agent in agents.detected(project):
        console.echo(f"  git-wt code-agent enable {agent.cli_friendly_name}")
    console.echo("  git-wt add <name>")
