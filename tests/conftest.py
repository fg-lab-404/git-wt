# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Shared fixtures and helpers: disposable git repos and a git-wt project layout."""

import contextlib
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import NoReturn

import click
import pytest
import tomli_w
from click.testing import CliRunner, Result

from git_wt import change_requests, shell, task, worktree
from git_wt.cli import REPOSITORY_ENV, cli
from git_wt.errors import ConfigError, ExitCode
from git_wt.external_clis import git as git_cli
from git_wt.locking import project_lock
from git_wt.project import Project
from git_wt.shell import CD_FILE_ENV, LOADED_ENV
from git_wt.task import TASK_CONFIG, task_config_text
from git_wt.tempdir import TEMP_DIR

GIT = shutil.which("git") or "git"
TEST_TEMP_DIR_ENV = "GIT_WT_TEST_TEMP_DIR"
# Python runs sitecustomize at startup, so git-wt processes a test starts pick up
# the test temp dir before any command runs.
CHILD_SITECUSTOMIZE = f"""\
import os
from pathlib import Path

try:
    from git_wt.tempdir import TEMP_DIR
except ImportError:
    pass
else:
    if path := os.environ.get({TEST_TEMP_DIR_ENV!r}):
        TEMP_DIR.path = Path(path)
"""
SUBMODULE = "lib"
FORK_PR_BRANCH = "pr/alice/pr-7-feature"
SAME_REPO_PR_BRANCH = "pr/bob/pr-8-gh-bob-8-head"
FORK_MR_BRANCH = "mr/alice/mr-12-feature"
SAME_REPO_MR_BRANCH = "mr/bob/mr-13-fix-login"
GITLAB_PROJECT_PATH = "org/team/app"
GITLAB_PROJECT_ID = "4242"
# A gh that knows two pull requests of the repository o/r: 7 from alice's fork
# (alice:feature), and 8 from its own branch gh/bob/8/head. Each call's working
# directory and arguments go to $FAKE_GH_LOG.
FAKE_PR_GH = """\
[ -n "${FAKE_GH_LOG:-}" ] && printf '%s %s\\n' "$PWD" "$*" >> "$FAKE_GH_LOG"
view() {
    printf '{"number": %s, "url": "https://github.com/o/r/pull/%s", ' "$1" "$1"
    printf '"author": {"login": "%s"}, "headRefName": "%s", ' "$2" "$3"
    printf '"headRepositoryOwner": {"login": "%s"}, ' "$4"
    printf '"isCrossRepository": %s}\\n' "$5"
}
case "$1 $2" in
    "pr view")
        case "$3" in
            7|alice:feature) view 7 alice feature alice true ;;
            8) view 8 bob gh/bob/8/head o false ;;
            *) echo "no pull requests found for branch \\"$3\\"" >&2; exit 1 ;;
        esac
        ;;
    "pr checkout")
        [ "$4" = --branch ] || { echo "unexpected gh call: $*" >&2; exit 2; }
        if [ -n "${FAKE_GH_CHECKOUT_FAILS:-}" ]; then
            echo "gh: checkout failed" >&2
            exit 1
        fi
        echo "branch '$5' set up to track the pull request"
        if [ "${6:-}" = --force ] && [ "$3" = 7 ]; then
            git fetch -q origin refs/pull/7/head && git reset -q --hard FETCH_HEAD
            exit
        fi
        head=gh/bob/8/head
        case "$3" in
            7) git fetch -q origin "refs/pull/7/head:$5" && git checkout -q "$5" &&
                   git config "branch.$5.remote" https://github.com/alice/r.git &&
                   git config "branch.$5.merge" refs/heads/feature ;;
            8) git fetch -q origin "+refs/heads/$head:refs/remotes/origin/$head" &&
                   git checkout -q -b "$5" --track "origin/$head" ;;
            *) false ;;
        esac || exit 1
        if [ -n "${FAKE_GH_HANG:-}" ]; then
            sleep 60 &
            echo $! > "$FAKE_GH_HANG"
            wait
        fi
        ;;
    "repo view")
        echo '{"nameWithOwner": "o/r", "url": "https://github.com/o/r"}'
        ;;
    "api graphql")
        printf '{"data": {"repository": {'
        sep=""
        while [ $# -gt 0 ]; do
            case "$1=${2:-}" in
                -F=n[0-9]*=*)
                    number=${2#*=}
                    oid=$(git ls-remote origin "refs/pull/$number/head" | cut -f1)
                    closings=""
                    if [ -n "${FAKE_GH_CLOSER:-}" ]; then
                        closings='{"closer": {"__typename": "'"$FAKE_GH_CLOSER"'"}}'
                    fi
                    printf '%s"%s": {"number": %s, ' "$sep" "${2%%=*}" "$number"
                    printf '"url": "https://github.com/o/r/pull/%s", ' "$number"
                    printf '"state": "%s", ' "${FAKE_GH_STATE:-OPEN}"
                    printf '"headRefOid": "%s", "commits": {"nodes": [' "$oid"
                    csep=""
                    for commit in ${FAKE_GH_COMMITS:-$oid}; do
                        printf '%s{"commit": {"oid": "%s"}}' "$csep" "$commit"
                        csep=","
                    done
                    printf ']}, "timelineItems": {"nodes": [%s]}}' "$closings"
                    sep=","
                    ;;
            esac
            shift
        done
        printf '}}}\\n'
        ;;
    *) echo "unexpected gh call: $*" >&2; exit 1 ;;
esac
"""


@dataclass(frozen=True)
class SubmoduleRepo:
    """The ``lib`` submodule that the ``submodule`` fixture makes, with its remote.

    main/ has ``first`` checked out; ``second`` is only on the remote.
    """

    origin: Path
    first: str
    second: str


def git(cwd: Path, *args: str) -> str:
    """Run git in ``cwd`` and return its stdout."""
    completed = subprocess.run(  # noqa: S603
        [GIT, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
    )
    return completed.stdout


def make_config(
    *,
    copy: Sequence[str] = (),
    post_create: Sequence[str] = (),
    pre_remove: Sequence[str] = (),
    post_update_locals: Sequence[str] = (),
    template: str | None = None,
) -> str:
    """Render a config with the given lists; everything else stays at its default."""
    data: dict[str, object] = {
        "version": 1,
        "manifest": {"copy": list(copy)},
        "hooks": {
            "post_create": list(post_create),
            "pre_remove": list(pre_remove),
            "post_update_locals": list(post_update_locals),
        },
    }
    if template is not None:
        data["naming"] = {"template": template}
    return tomli_w.dumps(data)


def make_provider_config(provider: str, *, base: str | None = None) -> str:
    """Return a config TOML string with ``[provider] type = provider``."""
    prefix = make_config() if base is None else base
    return f'{prefix}\n[provider]\ntype = "{provider}"\n'


def write_config(project: Project, text: str) -> None:
    """Replace the project's config file."""
    project.local_config_path.write_text(text)


def write_files(base: Path, files: Mapping[str, str]) -> None:
    """Write ``files`` (path relative to ``base`` → content), creating parents."""
    for rel, content in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)


def commit_files(checkout: Path, files: Mapping[str, str]) -> None:
    """Write ``files`` into ``checkout`` and commit them there."""
    write_files(checkout, files)
    git(checkout, "add", "--", *files)
    git(checkout, "commit", "-q", "-m", f"add {', '.join(files)}")


def commit_on_side_branch(checkout: Path) -> None:
    """Commit in ``checkout`` on a new branch ``side``, then switch back."""
    git(checkout, "switch", "-q", "-c", "side")
    commit_files(checkout, {"side.txt": "side\n"})
    git(checkout, "switch", "-q", "-")


def push_files(
    origin: Path,
    files: Mapping[str, str | None],
    *,
    branch: str = "main",
    submodule_path_to_commit: Mapping[str, str] | None = None,
) -> None:
    """Commit ``files`` on ``branch`` in a scratch clone of ``origin`` and push them.

    A file mapped to ``None`` is deleted. ``submodule_path_to_commit`` points the
    submodules at those paths to other commits in the same commit.
    """
    with tempfile.TemporaryDirectory() as scratch:
        clone = Path(scratch) / "clone"
        git(Path(scratch), "clone", "-q", str(origin), str(clone))
        if branch != "main":
            git(clone, "checkout", "-q", "-b", branch)
        removed = [path for path, content in files.items() if content is None]
        if removed:
            git(clone, "rm", "-q", "--", *removed)
        for path, commit in (submodule_path_to_commit or {}).items():
            cacheinfo = f"160000,{commit},{path}"
            git(clone, "update-index", "--add", "--cacheinfo", cacheinfo)
        written = {
            path: content for path, content in files.items() if content is not None
        }
        commit_files(clone, written)
        git(clone, "push", "-q", "origin", branch)


GH_NOT_ON_GITHUB = (
    "none of the git remotes configured for this repository point to a known "
    "GitHub host. To tell gh about a new GitHub host, please use `gh auth login`"
)
GLAB_NOT_ON_GITLAB = (
    "none of the git remotes configured for this repository point to a known "
    "GitLab host. Please use glab auth login to authenticate and configure a "
    "new host for glab."
)
GH_FORBIDDEN = "Resource not accessible by integration"
PROVIDER_ENV_VARS = (
    "GH_HOST",
    "GH_REPO",
    "GITLAB_HOST",
    "GL_HOST",
    "GITLAB_URI",
    "GITLAB_REPO",
    "GLAB_REMOTE_ALIAS",
)


def publish_pull_request(
    origin: Path,
    pr_number: int,
    files: Mapping[str, str | None],
    *,
    head: str | None = None,
    submodule_path_to_commit: Mapping[str, str] | None = None,
) -> str:
    """Give ``origin`` the head of pull request ``pr_number``; return its commit.

    The commit is at ``refs/pull/<number>/head``, as GitHub keeps it. With ``head``
    it is also that branch's tip, as for a pull request from the repository itself;
    without, it is on no branch, as for one from a fork. ``files`` and
    ``submodule_path_to_commit`` are as for ``push_files``.
    """
    branch = head or f"scratch/pull-{pr_number}"
    push_files(
        origin,
        files,
        branch=branch,
        submodule_path_to_commit=submodule_path_to_commit,
    )
    commit = git(origin, "rev-parse", f"refs/heads/{branch}").strip()
    git(origin, "update-ref", f"refs/pull/{pr_number}/head", commit)
    if head is None:
        git(origin, "update-ref", "-d", f"refs/heads/{branch}")
    return commit


def make_pr_worktree(project: Project, pr_number: int, branch: str, head: str) -> Path:
    """Check out pull request ``pr_number`` on ``branch`` as git-wt records it, sans gh.

    The pull request's head must be in origin (see ``publish_pull_request``), and
    ``head`` is its head label.
    """
    path = project.worktree_path(branch)
    git(project.main, "fetch", "-q", "origin", f"refs/pull/{pr_number}/head:{branch}")
    git(project.main, "worktree", "add", "-q", str(path), branch)
    tip = git(project.main, "rev-parse", branch).strip()
    url = f"https://github.com/o/r/pull/{pr_number}"
    change_requests.record_checkout(project.main, branch, url, head, tip)
    return path


def publish_merge_request(
    origin: Path,
    mr_iid: int,
    files: Mapping[str, str | None],
    *,
    head: str | None = None,
    submodule_path_to_commit: Mapping[str, str] | None = None,
) -> str:
    """Give ``origin`` the head of merge request ``mr_iid``; return its commit.

    The commit is at ``refs/merge-requests/<iid>/head``, as GitLab keeps it.
    """
    branch = head or f"scratch/mr-{mr_iid}"
    push_files(
        origin,
        files,
        branch=branch,
        submodule_path_to_commit=submodule_path_to_commit,
    )
    commit = git(origin, "rev-parse", f"refs/heads/{branch}").strip()
    git(origin, "update-ref", f"refs/merge-requests/{mr_iid}/head", commit)
    if head is None:
        git(origin, "update-ref", "-d", f"refs/heads/{branch}")
    return commit


def make_mr_worktree(
    project: Project,
    mr_iid: int,
    branch: str,
    head: str,
    *,
    project_id: str | None = GITLAB_PROJECT_ID,
) -> Path:
    """Check out merge request ``mr_iid`` on ``branch`` as git-wt records it."""
    path = project.worktree_path(branch)
    ref = f"refs/merge-requests/{mr_iid}/head:{branch}"
    git(project.main, "fetch", "-q", "origin", ref)
    git(project.main, "worktree", "add", "-q", str(path), branch)
    tip = git(project.main, "rev-parse", branch).strip()
    url = f"https://gitlab.com/{GITLAB_PROJECT_PATH}/-/merge_requests/{mr_iid}"
    change_requests.record_checkout(project.main, branch, url, head, tip)
    if project_id is not None:
        change_requests.record_checkout_project_id(project.main, branch, project_id)
    return path


def git_config(project: Project) -> str:
    """Return the text of main/'s git config file."""
    return (project.main / ".git" / "config").read_text()


def assert_rolled_back(
    project: Project,
    result: Result,
    branch: str,
    exit_code: ExitCode = ExitCode.FAILURE,
) -> None:
    """Check that a failed add of a pull request left nothing behind."""
    assert result.exit_code == exit_code
    assert "Rolling back" in result.output
    assert branch not in local_branches(project)
    assert branch not in git_config(project)
    assert not (project.worktrees_dir / "pr").exists()
    assert worktree.list_worktrees(project) == []


def gh_calls(log: Path) -> list[tuple[Path, str]]:
    """Return each call ``FAKE_PR_GH`` logged: its working directory and arguments."""
    if not log.exists():
        return []
    calls = (line.split(" ", 1) for line in log.read_text().splitlines())
    return [(Path(cwd).resolve(), args) for cwd, args in calls]


def write_script(path: Path, body: str) -> None:
    """Write an executable ``/bin/sh`` script at ``path`` that runs ``body``."""
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(0o755)


def make_worktree(project: Project, branch: str, path: Path | None = None) -> Path:
    """Create a worktree for ``branch`` via git, for tests not about ``add``.

    It goes at ``path`` when given, else at its place under worktrees/.
    """
    path = project.worktree_path(branch) if path is None else path
    git(project.main, "worktree", "add", "-q", "-b", branch, str(path), "origin/main")
    return path


def make_agent_worktree(project: Project, base: Path) -> Path:
    """Create a detached worktree under ``base``, outside the layout, as agents do."""
    path = base / "agent-worktrees" / "wt"
    git(project.main, "worktree", "add", "-q", "--detach", str(path), "origin/main")
    return path


def make_task(folder: Path) -> Path:
    """Make ``folder`` a task folder, for tests not about creating one."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / TASK_CONFIG).write_bytes(task_config_text())
    return folder


def make_task_member(folder: Path, project: Project, branch: str) -> Path:
    """Add a worktree of ``project`` on a new ``branch`` to task ``folder``, via git.

    The branch is recorded as made for it, and a readable task config lists the
    project, as ``git-wt task new`` records them.
    """
    path = make_worktree(project, branch, folder / project.root.name)
    task.mark_task_branch(project, branch)
    with contextlib.suppress(ConfigError):
        found = task.task_at(folder)
        if found is not None:
            found.record_project(project)
    return path


def local_branches(project: Project) -> set[str]:
    """Return the local branch names in main/."""
    return set(
        git(
            project.main,
            "for-each-ref",
            "--format=%(refname:short)",
            "refs/heads/",
        ).split(),
    )


def branch_of(path: Path) -> str:
    """Return the branch checked out at ``path``."""
    return git(path, "rev-parse", "--abbrev-ref", "HEAD").strip()


def head_of(path: Path) -> str:
    """Return the commit HEAD points at in ``path``."""
    return git(path, "rev-parse", "HEAD").strip()


def upstream_of(path: Path) -> str:
    """Return the remote branch the branch checked out at ``path`` tracks."""
    return git(path, "rev-parse", "--abbrev-ref", "@{upstream}").strip()


def mode(path: Path) -> int:
    """Return the permission bits of ``path`` itself."""
    return stat.S_IMODE(path.lstat().st_mode)


def same_path(path: str | Path, expected: Path) -> bool:
    """Return whether ``path``, printed or not, is ``expected``; empty is none."""
    return str(path) != "" and Path(path).resolve() == expected.resolve()


def enable(runner: CliRunner) -> Result:
    """Run ``code-agent enable claude-code --use-path`` and check it succeeded."""
    result = runner.invoke(cli, ["code-agent", "enable", "claude-code", "--use-path"])
    assert result.exit_code == ExitCode.OK, result.output
    return result


def move_temp_dir(monkeypatch: pytest.MonkeyPatch, path: Path) -> None:
    """Point git-wt's temp directory at ``path``, here and in git-wt processes."""
    monkeypatch.setattr(TEMP_DIR, "path", path)
    monkeypatch.setenv(TEST_TEMP_DIR_ENV, str(path))


@pytest.fixture(scope="session", autouse=True)
def _isolated_git(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep the user's git config, gh, glab, env, cd file, and temp dir out of tests.

    Failing ``gh`` and ``glab`` stubs come first on PATH; tests that need answers
    put their own scripted binary in front of them.
    """
    no_providers = tmp_path_factory.mktemp("no-providers")
    write_script(no_providers / "gh", 'echo "gh is disabled in tests" >&2\nexit 1')
    write_script(no_providers / "glab", 'echo "glab is disabled in tests" >&2\nexit 1')
    with pytest.MonkeyPatch.context() as env:
        site = tmp_path_factory.mktemp("child-site")
        (site / "sitecustomize.py").write_text(CHILD_SITECUSTOMIZE)
        env.setenv("PYTHONPATH", str(site), prepend=os.pathsep)
        move_temp_dir(env, tmp_path_factory.mktemp("git-wt-tmp"))
        env.setenv("PATH", f"{no_providers}{os.pathsep}{os.environ.get('PATH', '')}")
        env.setenv("GIT_CONFIG_GLOBAL", os.devnull)
        env.setenv("GIT_CONFIG_NOSYSTEM", "1")
        # git reads its default global ignore and attributes files from here.
        env.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg-config")))
        for var in (
            *REPOSITORY_ENV,
            *PROVIDER_ENV_VARS,
            "SHELL",
            "ZDOTDIR",
            CD_FILE_ENV,
            LOADED_ENV,
        ):
            env.delenv(var, raising=False)
        for role in ("AUTHOR", "COMMITTER"):
            env.setenv(f"GIT_{role}_NAME", "Test User")
            env.setenv(f"GIT_{role}_EMAIL", "test@example.com")
        yield


@pytest.fixture(scope="session")
def templates(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """Build the bare remote and the git-wt layout once; every test gets copies."""
    base = tmp_path_factory.mktemp("templates")
    seed = base / "seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    commit_files(seed, {"README.md": "# seed\n", ".gitignore": ".env\n.env.local\n"})
    origin = base / "origin.git"
    git(base, "clone", "-q", "--bare", str(seed), str(origin))
    root = base / "proj"
    root.mkdir()
    main = root / "main"
    git(base, "clone", "-q", str(origin), str(main))
    git(main, "config", "user.name", "Test User")
    git(main, "config", "user.email", "test@example.com")
    (root / "worktrees").mkdir()
    write_config(Project(root), make_config())
    return origin, root


@pytest.fixture
def origin(tmp_path: Path, templates: tuple[Path, Path]) -> Path:
    """Return a private copy of the bare remote."""
    copy = tmp_path / "origin.git"
    shutil.copytree(templates[0], copy)
    return copy


def copy_project(templates: tuple[Path, Path], origin: Path, root: Path) -> Project:
    """Copy the template layout to ``root``, pointing its main/ at ``origin``."""
    shutil.copytree(templates[1], root)
    config = root / "main" / ".git" / "config"
    config.write_text(config.read_text().replace(str(templates[0]), str(origin)))
    return Project(root)


@pytest.fixture
def project(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
) -> Project:
    """Return a private copy of the layout, pointing at this test's ``origin``."""
    return copy_project(templates, origin, tmp_path / "proj")


@pytest.fixture
def other_project(
    tmp_path: Path,
    origin: Path,
    templates: tuple[Path, Path],
) -> Project:
    """Return a second project, ``other``, cloned from the same ``origin``."""
    return copy_project(templates, origin, tmp_path / "other")


@pytest.fixture
def in_main(project: Project, monkeypatch: pytest.MonkeyPatch) -> Project:
    """Run the test from inside main/."""
    monkeypatch.chdir(project.main)
    return project


@pytest.fixture
def runner() -> CliRunner:
    """Return a click test runner."""
    return CliRunner()


@pytest.fixture(autouse=True)
def _no_claimed_cd_file() -> None:
    """Start every test without a cd file claimed by an earlier one."""
    shell.claim_cd_file()


@pytest.fixture
def prompt_checks_lock(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``click.confirm`` answer yes only if the project lock is free."""

    def confirm(*_args: object, **_kwargs: object) -> bool:
        with project_lock(project, timeout=0):
            return True

    monkeypatch.setattr(click, "confirm", confirm)


@pytest.fixture
def settings(project: Project) -> Path:
    """Create main/.claude/ and return the Claude Code settings path."""
    (project.main / ".claude").mkdir()
    return project.main / ".claude" / "settings.local.json"


@pytest.fixture
def bin_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Return a directory that comes first on PATH."""
    path = tmp_path / "bin"
    path.mkdir()
    monkeypatch.setenv("PATH", f"{path}{os.pathsep}{os.environ['PATH']}")
    return path


@pytest.fixture
def pr_gh(bin_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Put ``FAKE_PR_GH`` first on PATH; return the file that logs its calls."""
    write_script(bin_dir / "gh", FAKE_PR_GH)
    log = tmp_path / "gh-calls"
    monkeypatch.setenv("FAKE_GH_LOG", str(log))
    return log


@pytest.fixture
def pr_worktrees(project: Project, origin: Path) -> tuple[Path, Path]:
    """Check out pull requests 7 (from a fork) and 8 (from the repository)."""
    publish_pull_request(origin, 7, {"fix.txt": "fix\n"})
    publish_pull_request(origin, 8, {"same.txt": "same\n"}, head="gh/bob/8/head")
    return (
        make_pr_worktree(project, 7, FORK_PR_BRANCH, "alice:feature"),
        make_pr_worktree(project, 8, SAME_REPO_PR_BRANCH, "gh/bob/8/head"),
    )


@pytest.fixture
def submodule(tmp_path: Path, project: Project, origin: Path) -> SubmoduleRepo:
    """Give origin's main a ``lib`` submodule, which main/ checks out.

    main/ recurses into submodules, as ``submodule.recurse`` asks. The remote of
    ``lib`` gains a second commit after main/ checks it out.
    """
    seed = tmp_path / "lib-seed"
    seed.mkdir()
    git(seed, "init", "-q", "-b", "main")
    commit_files(seed, {"lib.txt": "one\n"})
    first = head_of(seed)
    lib_origin = tmp_path / "lib.git"
    git(tmp_path, "clone", "-q", "--bare", str(seed), str(lib_origin))
    gitmodules = (
        f'[submodule "{SUBMODULE}"]\n\tpath = {SUBMODULE}\n\turl = {lib_origin}\n'
    )
    push_files(
        origin,
        {".gitmodules": gitmodules},
        submodule_path_to_commit={SUBMODULE: first},
    )
    git(project.main, "pull", "-q")
    allow_file = ("-c", "protocol.file.allow=always")
    git(project.main, *allow_file, "submodule", "update", "--init", "-q")
    git(project.main, "config", "submodule.recurse", "true")
    push_files(lib_origin, {"lib.txt": "two\n"})
    second = head_of(lib_origin)
    return SubmoduleRepo(lib_origin, first, second)


@pytest.fixture
def gh_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``gh`` look uninstalled."""
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: None if name == "gh" else real_which(name),
    )


@pytest.fixture
def glab_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``glab`` look uninstalled."""
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: None if name == "glab" else real_which(name),
    )


@pytest.fixture
def providers_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make both ``gh`` and ``glab`` look uninstalled."""
    real_which = shutil.which
    monkeypatch.setattr(
        shutil,
        "which",
        lambda name: None if name in {"gh", "glab"} else real_which(name),
    )


@pytest.fixture
def status_forbidden(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail the test if anything reads a worktree's git status."""

    def no_status(*_args: object, **_kwargs: object) -> NoReturn:
        pytest.fail("git status ran")

    monkeypatch.setattr(git_cli, "status_counts", no_status)


@pytest.fixture
def temp_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Move git-wt's temp directory under ``tmp_path``; it is created on first use."""
    path = tmp_path / "git-wt-tmp"
    move_temp_dir(monkeypatch, path)
    return path


@pytest.fixture
def cd_file(temp_dir: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Act as the shell integration: create an empty cd file and point git-wt at it."""
    TEMP_DIR.ensure()
    path = temp_dir / "cd-test"
    path.touch()
    monkeypatch.setenv(CD_FILE_ENV, str(path))
    return path
