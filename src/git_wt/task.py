# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Task folders: one folder holding worktrees from several git-wt managed projects."""

import contextlib
import functools
import os
import re
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from git_wt import change_requests, console, naming
from git_wt.config import TomlTable, load_toml
from git_wt.errors import ConfigError, GitWtError, NotAProjectError
from git_wt.external_clis import git
from git_wt.project import (
    NO_WORKING_DIRECTORY,
    Project,
    canonical_path_on_disk,
    canonical_root,
    comparable_path,
    find_project,
    nearest_existing_parent,
)

TASK_CONFIG = ".git-wt-task.toml"
SUPPORTED_VERSION = 1
NOT_A_TASK = (
    "not inside a git-wt task folder (create one with: git-wt task new <dir> <repo>...)"
)
# Set to true on each branch git-wt makes for a task worktree.
TASK_BRANCH_KEY = "git-wt-task"


@dataclass(frozen=True)
class Task:
    """A task folder, and the roots of the projects its task config lists."""

    path: Path
    projects: tuple[Path, ...] = ()

    @property
    def topic(self) -> str:
        """Return the topic ``task new`` and ``task add`` name branches after.

        It is the folder's name, normalized as ``git-wt add`` normalizes a name.
        """
        return topic_of(self.path)

    @property
    def config_path(self) -> Path:
        """Return the task config file, which makes the folder a task."""
        return self.path / TASK_CONFIG

    def entries_besides_config(self) -> list[str]:
        """Return the names in the task folder other than its task config, sorted.

        api/, web/, .git-wt-task.toml  -> ["api", "web"]
        .git-wt-task.toml alone        -> []
        .DS_Store, .git-wt-task.toml   -> []   (files macOS adds on its own)
        """
        return sorted(
            e.name
            for e in self.path.iterdir()
            if e.name != TASK_CONFIG and not _is_os_metadata(e.name)
        )

    def member_path(self, project: Project) -> Path:
        """Return where ``project``'s worktree goes in this task."""
        return self.path / project.root.name

    def _write_projects(self, projects: Sequence[Path], bad_root: Path) -> None:
        """Atomically write ``projects`` to this task's config."""
        try:
            text = task_config_text(projects)
        except UnicodeEncodeError as exc:
            msg = (
                f"{bad_root}: the path is not valid UTF-8, so {self.config_path} can't "
                "list it"
            )
            raise GitWtError(msg) from exc
        staged = self.path / f"{TASK_CONFIG}.{os.getpid()}.tmp"
        try:
            staged.write_bytes(text)
            staged.replace(self.config_path)
        finally:
            staged.unlink(missing_ok=True)

    def record_project(self, project: Project) -> None:
        """List ``project`` in this task's config; the caller holds the task lock."""
        current = task_at(self.path)
        if current is None:
            msg = f"{self.path} is no longer a git-wt task folder"
            raise GitWtError(msg)
        root = canonical_root(project.root)
        if any(comparable_path(existing) == root for existing in current.projects):
            return
        self._write_projects((*current.projects, root), root)

    def replace_project(self, old_root: Path | None, new_root: Path) -> bool:
        """Replace ``old_root`` with ``new_root`` in this task's config.

        Returns whether the config changed. The caller holds the task lock.
        Entries matching ``old_root`` become ``new_root``; duplicates collapse,
        and ``new_root`` is appended when absent.
        """
        current = task_at(self.path)
        if current is None:
            msg = f"{self.path} is no longer a git-wt task folder"
            raise GitWtError(msg)
        target = canonical_root(new_root)
        old_key = None if old_root is None else comparable_path(old_root)
        updated: list[Path] = []
        seen: set[Path] = set()
        for root in current.projects:
            key = comparable_path(root)
            if old_key is not None and key == old_key:
                mapped, mapped_key = target, target
            else:
                mapped, mapped_key = root, key
            if mapped_key not in seen:
                seen.add(mapped_key)
                updated.append(mapped)
        if target not in seen:
            updated.append(target)
        if tuple(updated) == current.projects:
            return False
        self._write_projects(updated, target)
        return True

    def remove(self) -> list[str]:
        """Delete the task config, then the folder when nothing else is in it.

        Return what keeps the folder. Raise before deleting anything when a folder
        to change is not writable.

        .git-wt-task.toml alone        -> []        (the folder is gone)
        api/, .git-wt-task.toml        -> ["api"]   (the folder stays)
        """
        kept = self.entries_besides_config()
        for folder in (self.path,) if kept else (self.path, self.path.parent):
            if not os.access(folder, os.W_OK | os.X_OK):
                msg = f"{console.tilde_path(folder)} is not writable"
                raise GitWtError(msg)
        self.config_path.unlink(missing_ok=True)
        if not kept:
            _remove_os_metadata(self.path)
            self.path.rmdir()
        return kept


def task_at(folder: Path) -> Task | None:
    """Return the task whose config is in ``folder``, or ``None`` when it has none.

    A folder git-wt can't search has none.
    """
    config = folder / TASK_CONFIG
    try:
        present = config.is_file()
    except OSError:
        present = False
    if not present:
        return None
    table = TomlTable(config, "", load_toml(config))
    table.check_version_support(SUPPORTED_VERSION, "task")
    projects = tuple(Path(root) for root in table.texts("projects"))
    if not all(root.is_absolute() for root in projects):
        msg = f"{config}: 'projects' must hold absolute paths"
        raise ConfigError(msg)
    return Task(folder.resolve(), projects)


def task_config_text(projects: Sequence[Path] = ()) -> bytes:
    """Return the task config of a task whose worktrees come from ``projects``."""
    listed = ", ".join(_toml_string(str(root)) for root in projects)
    return (
        "# Marks a git-wt task folder. See: git-wt task -h\n"
        f"version = {SUPPORTED_VERSION}\n"
        "# Projects git-wt was asked to add a worktree here for; "
        "task remove checks each.\n"
        f"projects = [{listed}]\n"
    ).encode()


def _toml_string(text: str) -> str:
    """Return ``text`` as a TOML basic string."""
    escaped = text.replace("\\", "\\\\").replace('"', '\\"')
    escaped = re.sub(r"[\x00-\x1f\x7f]", lambda m: f"\\u{ord(m[0]):04x}", escaped)
    return f'"{escaped}"'


def topic_of(folder: Path) -> str:
    """Return the topic ``folder``'s name gives, normalized as ``git-wt add`` does.

    A name that reads as a pull/merge request, before or after normalizing, is
    an error.
    """
    name = folder.name
    try:
        topic = naming.normalize(name)
    except GitWtError as exc:
        msg = f"{folder}: {exc}"
        raise GitWtError(msg) from exc
    if (
        change_requests.parse(name) is not None
        or change_requests.parse(topic) is not None
    ):
        msg = (
            f"{folder}: {name!r} reads as a pull/merge request; "
            "give the task another name"
        )
        raise GitWtError(msg)
    return topic


def _task_of_parent_folder(path: Path) -> Task | None:
    """Return the task whose folder directly holds ``path``, or ``None``.

    An unreadable task config is reported once per process and treated as no task.
    """
    try:
        return task_at(path.parent)
    except ConfigError as exc:
        _warn_once(str(exc))
        return None


@functools.cache
def _warn_once(problem: str) -> None:
    """Warn about ``problem`` the first time it comes up."""
    console.warn(problem)


def worktree_task(project: Project, path: Path) -> Task | None:
    """Return the task whose folder holds ``project``'s worktree at ``path``, if any.

    A worktree under ``worktrees/`` is in no task.
    """
    if project.worktree_name(path) is not None:
        return None
    return _task_of_parent_folder(path)


def is_in_task_folder(worktree_path: Path) -> bool:
    """Return whether the folder holding ``worktree_path`` has a task config.

    tasks/fix-login/api  -> True    (tasks/fix-login has one, readable or not)
    scratch/wt           -> False
    """
    try:
        return (worktree_path.parent / TASK_CONFIG).is_file()
    except OSError:
        return False


def mark_task_branch(project: Project, branch: str) -> None:
    """Record in ``project`` that git-wt made ``branch`` for a task worktree."""
    key = git.branch_config_key(branch, TASK_BRANCH_KEY)
    git.config_set(project.main, key, "true")


def is_task_branch(project: Project, branch: str | None) -> bool:
    """Return whether git-wt made ``branch`` for a task worktree.

    branch passed to mark_task_branch  -> True
    any other branch                   -> False
    None (a detached worktree)         -> False
    """
    if branch is None:
        return False
    pairs = git.config_key_value_pairs(
        project.main,
        rf"^branch\..+\.{TASK_BRANCH_KEY}$",
    )
    return pairs.get(git.branch_config_key(branch, TASK_BRANCH_KEY)) == "true"


def find_task() -> Task:
    """Walk up from the working directory to the nearest task."""
    try:
        origin = Path.cwd().resolve()
    except OSError as exc:
        raise GitWtError(NO_WORKING_DIRECTORY) from exc
    for candidate in (origin, *origin.parents):
        found = task_at(candidate)
        if found is not None:
            return found
    raise GitWtError(NOT_A_TASK)


def normalize_task_folder_path(folder: Path) -> Path:
    """Convert a freeform, user-typed path to a normalized, canonical path.

    ~/tasks/Fix Login  ->  ~/tasks/fix-login
    ~/tasks/fix-login  ->  ~/tasks/fix-login
    ~/tasks/7          ->  error (reads as a pull/merge request)
    """
    path = canonical_path_on_disk(folder)
    if task_at(path) is not None:
        return path
    if folder.name in {"", ".."}:
        msg = (
            f"{folder}: end the path in the task folder's name, as in ~/tasks/fix-login"
        )
        raise GitWtError(msg)
    name = topic_of(folder)
    path = canonical_path_on_disk(folder.parent / name)
    if name != folder.name:
        naming.note_normalized(folder.name, path.name)
    if path.name != name and topic_of(path) != name:
        console.note(
            f"{folder.parent / name} links to {path}; the task is named {path.name}",
        )
    return path


@contextmanager
def open_task(path: Path) -> Generator[Task]:
    """Yield the task at ``path``, creating the folder and its task config if needed.

    existing task folder       -> that task; nothing changes on exit
    new or empty folder        -> a new task; on exit, its task config and the
                                  folders made for it go when nothing else landed
    folder with other files    -> error
    folder inside a project    -> error
    """
    base = nearest_existing_parent(path)
    found, wrote = _open_or_create_task(path, base)
    try:
        yield found
    finally:
        if wrote:
            _rollback_new_task(found, base)


def _open_or_create_task(path: Path, base: Path) -> tuple[Task, bool]:
    """Return the task at ``path`` and whether this call wrote its task config.

    A task config this call fails to write is rolled back with the folders made for it
    below ``base``.
    """
    _check_location(path, base)
    existing = task_at(path)
    if existing is not None:
        return existing, False
    if path.exists() and (
        not path.is_dir()
        or any(not _is_os_metadata(entry.name) for entry in path.iterdir())
    ):
        msg = f"{path} exists and is not a git-wt task folder; use a new or empty one"
        raise GitWtError(msg)
    made = Task(path)
    try:
        path.mkdir(parents=True, exist_ok=True)
        with made.config_path.open("xb") as handle:
            handle.write(task_config_text())
    except FileExistsError:
        joined = task_at(path)
        if joined is None:
            raise
        return joined, False
    except BaseException:
        _rollback_new_task(made, base)
        raise
    return made, True


def _check_location(path: Path, base: Path) -> None:
    """Refuse a task folder at ``path`` inside a git-wt managed project.

    ``base`` is ``path`` or its nearest existing parent.
    """
    try:
        project = find_project(base, allow_moved=True)
    except NotAProjectError:
        return
    msg = (
        f"{path} is inside the git-wt managed project at {project.root}; "
        "put the task folder outside it"
    )
    raise GitWtError(msg)


def _is_os_metadata(name: str) -> bool:
    """Return whether ``name`` is a file macOS adds to a folder on its own.

    .DS_Store  -> True    (Finder's view settings)
    ._api      -> True    (an AppleDouble file)
    api        -> False
    """
    return name == ".DS_Store" or name.startswith("._")


def _remove_os_metadata(folder: Path) -> None:
    """Delete the files macOS added to ``folder`` on its own, so it can go."""
    for entry in folder.iterdir():
        if _is_os_metadata(entry.name) and entry.is_file():
            entry.unlink(missing_ok=True)


def _rollback_new_task(made: Task, base: Path) -> None:
    """Delete a task config this command wrote, and the empty folders below ``base``.

    ``base`` is the nearest folder that existed before. Nothing happens once
    anything else is in the task folder.
    """
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        if made.entries_besides_config():
            return
        made.config_path.unlink(missing_ok=True)
        _remove_os_metadata(made.path)
    _prune_empty_folders(made.path, base)


def _prune_empty_folders(folder: Path, base: Path) -> None:
    """Delete the empty folders from ``folder`` up to ``base``, which stays.

    Stop at the first folder that can't be deleted. A folder already gone is skipped.
    """
    for each in (folder, *folder.parents):
        if each == base:
            return
        try:
            each.rmdir()
        except FileNotFoundError:
            continue
        except OSError:
            return
