# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Project root detection and layout paths."""

import fcntl
import os
import sys
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from git_wt import console
from git_wt.errors import ConfigError, GitError, GitWtError, NotAProjectError
from git_wt.external_clis import git

MAIN_DIR = "main"
WORKTREES_DIR = "worktrees"
CONFIG_NAME = "git-wt.toml"
SHARED_CONFIG_REL = Path("tooling") / CONFIG_NAME
PROJECT_ROOT_KEY = "git-wt.project-root"
GITDIR_PREFIX = "gitdir:"
# The buffer size fcntl's F_GETPATH fills on macOS.
MAXPATHLEN = 1024
NOT_A_PROJECT = "Not a git-wt managed project (run: git-wt clone <url> <path>)"
NO_WORKING_DIRECTORY = "the working directory no longer exists; cd somewhere that does"


@dataclass(frozen=True)
class Project:
    """A git-wt project root: ``main/`` plus ``worktrees/``."""

    root: Path

    @property
    def main(self) -> Path:
        """Return the canonical checkout."""
        return self.root / MAIN_DIR

    @property
    def worktrees_dir(self) -> Path:
        """Return the directory holding every worktree."""
        return self.root / WORKTREES_DIR

    @property
    def shared_config_path(self) -> Path:
        """Return where the repo commits a config shared with the team."""
        return self.main / SHARED_CONFIG_REL

    @property
    def local_config_path(self) -> Path:
        """Return the config file in the project root, outside every checkout."""
        return self.root / CONFIG_NAME

    def config_path(self) -> Path | None:
        """Return the config in use: the shared one, else the local one, else None."""
        shared = self.shared_config_path
        if shared.is_file():
            return shared
        if shared.exists(follow_symlinks=False):
            msg = f"{shared}: must be a file or a symlink to a file; fix or remove it"
            raise ConfigError(msg)
        return self.local_config_path if self.local_config_present() else None

    def local_config_present(self) -> bool:
        """Return whether the local config exists; raise unless it is a regular file."""
        local = self.local_config_path
        if not local.exists(follow_symlinks=False):
            return False
        if local.is_symlink() or not local.is_file():
            msg = (
                f"{local}: must be a regular file; replace it with a copy of the config"
            )
            raise ConfigError(msg)
        return True

    def shared_config_committed(self) -> bool:
        """Return whether the shared config is a file in ``main/`` that git tracks."""
        path = self.shared_config_path
        if not path.is_file():
            return False
        try:
            return path.name in git.tracked(path.parent, [path.name])
        except GitError:
            return False

    def local_config_shadowed(self) -> bool:
        """Return whether a committed shared config hides the local one."""
        return self.local_config_path.is_file() and self.shared_config_committed()

    def worktree_path(self, branch: str) -> Path:
        """Return where the worktree for ``branch`` lives."""
        return self.worktrees_dir / branch

    def worktree_name(self, path: Path) -> str | None:
        """Return ``path``'s location under ``worktrees/``, or ``None`` outside it."""
        try:
            relative = path.resolve().relative_to(self.worktrees_dir.resolve())
        except ValueError:
            return None
        return relative.as_posix()

    def record_root(self) -> None:
        """Record this project's canonical root in main/'s local git config."""
        git.config_set(self.main, PROJECT_ROOT_KEY, str(canonical_root(self.root)))

    def recorded_root(self) -> Path | None:
        """Return the project root recorded in main/'s git config, or ``None``."""
        try:
            value = git.config_get_local(self.main, PROJECT_ROOT_KEY)
        except GitError:
            return None
        return Path(value) if value is not None and value != "" else None


@dataclass(frozen=True)
class WorktreeAdminEntry:
    """One worktree metadata folder under ``main/.git/worktrees/<name>``."""

    name: str
    path: Path
    raw_gitdir: str

    def resolved_gitdir(self, base: Path | None = None) -> Path:
        """Return this entry's ``gitdir`` target resolved relative to ``base``."""
        return comparable_path((base or self.path) / Path(self.raw_gitdir))


def nearest_existing_parent(path: Path) -> Path:
    """Return ``path``, or its nearest parent, that exists."""
    return next(p for p in (path, *path.parents) if p.exists())


def canonical_path_on_disk(path: Path) -> Path:
    """Return ``path`` resolved, its existing part in the case the file system stores.

    On macOS that is the case the working directory has, whatever case the path
    was typed in.
    """
    resolved = path.resolve()
    if sys.platform != "darwin":
        return resolved
    existing = nearest_existing_parent(resolved)
    try:
        fd = os.open(existing, os.O_RDONLY | os.O_NONBLOCK)
        try:
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(MAXPATHLEN))
        finally:
            os.close(fd)
    except OSError:
        return resolved
    stored = Path(os.fsdecode(raw.split(b"\0", 1)[0]))
    return stored / resolved.relative_to(existing)


def comparable_path(path: Path) -> Path:
    """Return ``path`` resolved, in a form two paths to one folder compare equal in.

    git on macOS records paths in NFC, while the file system can hand them back in
    NFD, as for an accented folder name Finder made:

        macOS: a path with an accent stored as e + U+0301 (NFD)  -> U+00E9 (NFC)
        elsewhere                                                -> path.resolve()
    """
    resolved = path.resolve()
    if sys.platform != "darwin":
        return resolved
    return Path(unicodedata.normalize("NFC", str(resolved)))


def canonical_root(path: Path) -> Path:
    """Return ``path`` resolved with true on-disk case and macOS NFC normalization."""
    on_disk = canonical_path_on_disk(path)
    if sys.platform != "darwin":
        return on_disk
    return Path(unicodedata.normalize("NFC", str(on_disk)))


def read_admin_gitdir(admin_dir: Path) -> Path | None:
    """Return the resolved ``.git`` target in ``admin_dir/gitdir``, or ``None``."""
    try:
        raw = (admin_dir / "gitdir").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    if not raw:
        return None
    return comparable_path(admin_dir / Path(raw))


def worktree_admin_entries(project: Project) -> dict[str, WorktreeAdminEntry]:
    """Return every readable worktree admin entry under ``main/.git/worktrees/``."""
    admin_root = canonical_root(project.root) / MAIN_DIR / ".git" / WORKTREES_DIR
    try:
        children = sorted(admin_root.iterdir())
    except OSError:
        return {}
    entries: dict[str, WorktreeAdminEntry] = {}
    for child in children:
        try:
            raw = (child / "gitdir").read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            continue
        if raw:
            entries[child.name] = WorktreeAdminEntry(child.name, child, raw)
    return entries


def same_file(first: Path, second: Path) -> bool:
    """Return whether ``first`` and ``second`` refer to the same file or folder."""
    try:
        return first.samefile(second)
    except OSError:
        return False


def owned_by_other_live_project(
    backlink: Path,
    dot_git: Path,
    admin_path: Path,
) -> bool:
    """Return whether ``backlink`` is a distinct live admin dir owning ``dot_git``."""
    if same_file(backlink, admin_path):
        return False
    recorded = read_admin_gitdir(backlink)
    if recorded is None:
        return False
    return recorded == comparable_path(dot_git) or same_file(recorded, dot_git)


def read_gitdir_pointer_info(dot_git: Path) -> tuple[Path, bool] | None:
    """Return ``(resolved_target, is_relative)`` for a worktree ``.git`` file.

    Returns ``None`` when ``dot_git`` is not a readable ``gitdir:`` file.
    """
    try:
        first_line = dot_git.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, UnicodeDecodeError, IndexError):
        return None
    if not first_line.startswith(GITDIR_PREFIX):
        return None
    raw = first_line.removeprefix(GITDIR_PREFIX).strip()
    if not raw:
        return None
    raw_path = Path(raw)
    return comparable_path(dot_git.parent / raw_path), not raw_path.is_absolute()


def read_gitdir_pointer(dot_git: Path) -> Path | None:
    """Return the resolved gitdir target of a linked worktree's ``.git`` file.

    Returns ``None`` when ``dot_git`` is not a readable ``gitdir:`` file.
    """
    info = read_gitdir_pointer_info(dot_git)
    return None if info is None else info[0]


def root_from_worktree_admin(gitdir: Path, admin_name: str) -> Path | None:
    """Return ``<root>`` when ``gitdir`` is ``<root>/main/.git/worktrees/<name>``.

    Returns ``None`` otherwise.
    """
    if (
        gitdir.name == admin_name
        and gitdir.parent.name == WORKTREES_DIR
        and gitdir.parent.parent.name == ".git"
        and gitdir.parent.parent.parent.name == MAIN_DIR
    ):
        return gitdir.parent.parent.parent.parent
    return None


def moved_root_from_backlink(
    backlink: Path,
    admin_name: str,
    current_root: Path,
    *,
    expected_admin: Path | None = None,
) -> Path | None:
    """Return ``old_root`` if ``backlink`` points to another project's admin dir."""
    old_root = root_from_worktree_admin(backlink, admin_name)
    if old_root is None or old_root == current_root:
        return None
    if expected_admin is not None and (
        backlink == comparable_path(expected_admin)
        or same_file(backlink, expected_admin)
    ):
        return None
    return old_root


def moved_root_from_dot_git(
    dot_git: Path,
    admin_name: str,
    current_root: Path,
    *,
    expected_admin: Path | None = None,
) -> Path | None:
    """Return ``old_root`` if ``dot_git`` points to another project's admin dir."""
    backlink = read_gitdir_pointer(dot_git)
    if backlink is None:
        return None
    return moved_root_from_backlink(
        backlink,
        admin_name,
        current_root,
        expected_admin=expected_admin,
    )


def _moved_internal_worktree_root(
    project: Project,
    recorded_dot_git: Path,
    admin_name: str,
    current_root: Path,
) -> Path | None:
    """Return ``old_root`` if a missing internal worktree exists at its new place."""
    if recorded_dot_git.name != ".git":
        return None
    wt_path = recorded_dot_git.parent
    for ancestor in wt_path.parents:
        if ancestor.name != WORKTREES_DIR:
            continue
        rel = wt_path.relative_to(ancestor)
        old_root = moved_root_from_dot_git(
            project.worktrees_dir / rel / ".git",
            admin_name,
            current_root,
        )
        if old_root is not None:
            return old_root
    return None


def _moved_root_from_admin_entry(
    project: Project,
    entry: WorktreeAdminEntry,
    current_root: Path,
) -> Path | None:
    """Return ``old_root`` if admin dir ``entry`` links to another project root."""
    resolved_target = entry.resolved_gitdir()
    backlink = read_gitdir_pointer(resolved_target)
    if backlink is not None:
        if owned_by_other_live_project(backlink, resolved_target, entry.path):
            return _moved_internal_worktree_root(
                project,
                resolved_target,
                entry.name,
                current_root,
            )
        return moved_root_from_backlink(
            backlink,
            entry.name,
            current_root,
            expected_admin=entry.path,
        )
    if resolved_target.exists():
        return None
    return _moved_internal_worktree_root(
        project,
        resolved_target,
        entry.name,
        current_root,
    )


def detect_moved_project(project: Project) -> Path | None:
    """Return the previous project root when ``project`` moved, else ``None``.

    Checks ``git-wt.project-root`` first, then inspects ``main/.git/worktrees/*``
    for links that point back to another project root.
    """
    current_root = canonical_root(project.root)
    stored = project.recorded_root()
    if stored is not None and comparable_path(stored) != current_root:
        return stored
    for entry in worktree_admin_entries(project).values():
        old_root = _moved_root_from_admin_entry(project, entry, current_root)
        if old_root is not None:
            return old_root
    return None


def moved_project_message(project: Project, old_root: Path) -> str:
    """Return the user-facing message prompting ``git-wt repair`` for ``old_root``."""
    old = console.tilde_path(old_root)
    now = console.tilde_path(project.root)
    return f"project folder moved (was {old}, now {now}); run: git-wt repair"


def require_not_moved(project: Project) -> None:
    """Raise ``GitWtError`` when ``project`` moved outside git-wt."""
    old_root = detect_moved_project(project)
    if old_root is not None:
        raise GitWtError(moved_project_message(project, old_root))


def is_managed_project_root(path: Path) -> bool:
    """Return whether ``path`` is the root of a git-wt managed project.

    The markers are a git checkout at ``main/`` and a ``worktrees/`` directory.
    """
    return (path / MAIN_DIR / ".git").exists() and (path / WORKTREES_DIR).is_dir()


def _from_git(origin: Path) -> Project | None:
    """Return the project whose ``main/`` is the git repo of ``origin``, or None.

    Asks git where ``origin``'s main checkout is. If that checkout is
    ``<project>/main``, the project is ``<project>``.
    """
    if not origin.is_dir():
        return None
    common = git.common_dir(origin)
    if common is None:
        return None
    main = common.parent
    if main.name == MAIN_DIR and is_managed_project_root(main.parent):
        return Project(main.parent)
    return None


def _resolve_origin(start: Path | None) -> Path:
    """Return ``start`` (default: cwd) resolved; raise if cwd no longer exists."""
    try:
        return (start if start is not None else Path.cwd()).resolve()
    except OSError as exc:
        raise NotAProjectError(NO_WORKING_DIRECTORY) from exc


def _enclosing_project(origin: Path) -> Project | None:
    """Return the managed project whose directory tree holds ``origin``, or ``None``."""
    return next(
        (
            Project(candidate)
            for candidate in (origin, *origin.parents)
            if is_managed_project_root(candidate)
        ),
        None,
    )


def find_enclosing_project(start: Path | None = None) -> Project | None:
    """Walk up from ``start`` (default: cwd) to the enclosing project root, or None."""
    return _enclosing_project(_resolve_origin(start))


def find_project(start: Path | None = None, *, allow_moved: bool = False) -> Project:
    """Walk up from ``start`` (default: the working directory) to the nearest root.

    A worktree outside the layout leads back to its project through git. Unless
    ``allow_moved`` is true, a project whose folder moved outside git-wt raises
    ``GitWtError`` prompting ``git-wt repair``.
    """
    origin = _resolve_origin(start)
    found = _enclosing_project(origin)
    if found is None:
        found = _from_git(origin)
    if found is None:
        raise NotAProjectError(NOT_A_PROJECT)
    if not allow_moved:
        require_not_moved(found)
    return found
