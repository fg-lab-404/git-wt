# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Project and task folder locks, so concurrent git-wt commands never interleave."""

import fcntl
import hashlib
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TextIO

from git_wt import task
from git_wt.config import ProjectConfig, load_project_config
from git_wt.errors import GitWtError, LockTimeoutError
from git_wt.log import logger
from git_wt.project import Project, find_project
from git_wt.task import Task
from git_wt.tempdir import TEMP_DIR

LOCK_TIMEOUT = 60.0
POLL_INTERVAL = 0.1


def lock_path(project: Project) -> Path:
    """Return the lock file for ``project``; symlinked roots map to the same file."""
    return _lock_file(str(project.root.resolve()))


def _lock_file(key: str) -> Path:
    """Return the lock file for ``key``."""
    digest = hashlib.sha256(os.fsencode(key)).hexdigest()[:16]
    return TEMP_DIR.path / f"lock-{digest}"


def _try_lock(handle: TextIO, path: Path) -> bool:
    """Lock ``handle`` without waiting; True only if ``path`` still names its file.

    A holder deletes the lock file on release, so a waiter can end up locking a
    file that is no longer at ``path``.
    """
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        linked = path.lstat()
    except (BlockingIOError, FileNotFoundError):
        return False
    return os.path.samestat(linked, os.fstat(handle.fileno()))


@contextmanager
def project_lock(project: Project, *, timeout: float = LOCK_TIMEOUT) -> Generator[None]:
    """Hold the project lock for the duration of the block, then delete its file."""
    with _held(lock_path(project), str(project.root), timeout):
        logger.info("project %s: lock acquired", project.root)
        yield


@contextmanager
def task_lock(folder: Path, *, timeout: float = LOCK_TIMEOUT) -> Generator[None]:
    """Hold the lock for task folder ``folder``, which need not exist yet.

    Take it before any project lock.
    """
    with _held(_lock_file(f"task:{folder}"), f"task folder {folder}", timeout):
        logger.info("task folder %s: lock acquired", folder)
        yield


@contextmanager
def locked_task() -> Generator[Task]:
    """Find the task around the working directory and hold its lock."""
    found = task.find_task()
    with task_lock(found.path):
        current = task.task_at(found.path)
        if current is None:
            raise GitWtError(task.NOT_A_TASK)
        yield current


@contextmanager
def _held(path: Path, what: str, timeout: float) -> Generator[None]:
    """Hold the lock file at ``path``, the lock for ``what``, then delete it."""
    deadline = time.monotonic() + timeout
    waiting = False
    while True:
        try:
            handle = TEMP_DIR.open(path.name)
        except OSError as exc:
            msg = f"cannot open lock file {path}: {exc.strerror}"
            raise GitWtError(msg) from exc
        if _try_lock(handle, path):
            break
        handle.close()
        if time.monotonic() >= deadline:
            msg = (
                f"another git-wt command holds the lock for {what} "
                f"({path}); gave up after {timeout:.0f}s"
            )
            raise LockTimeoutError(msg)
        if not waiting:
            logger.info("waiting for another git-wt command to release %s", path)
            waiting = True
        time.sleep(POLL_INTERVAL)
    with handle:
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


@contextmanager
def locked_project(
    start: Path | None = None,
    *,
    warn_unknown: bool = True,
) -> Generator[tuple[Project, ProjectConfig]]:
    """Find the project at ``start``, hold its lock, and load its config."""
    project = find_project(start)
    with project_lock(project):
        yield project, load_project_config(project, warn_unknown=warn_unknown)
