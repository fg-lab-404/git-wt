# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Resolve ``[manifest] copy`` into files and carry them from main/ into worktrees."""

import filecmp
import shutil
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from git_wt.config import ProjectConfig
from git_wt.external_clis import git
from git_wt.project import Project

GLOB_CHARS = frozenset("*?[")


@dataclass(frozen=True)
class ManifestEntry:
    """A local-only file copied from main/ into each worktree.

    Attributes:
        rel: Its path relative to main/ and to each worktree.
        source: The file in main/.

    """

    rel: str
    source: Path


class ManifestChangeState(StrEnum):
    """How a worktree's copy compares with main/."""

    NEW = "new"
    DIFFERS = "differs"


@dataclass(frozen=True)
class ManifestChange:
    """One manifest entry and its state in a given worktree."""

    entry: ManifestEntry
    state: ManifestChangeState


def _expand(main: Path, pattern: str) -> Iterator[Path]:
    recursive = pattern.endswith("/")
    parts = pattern.rstrip("/").split("/")
    if parts[-1] == "**":
        recursive = True
        parts.pop()
    stripped = "/".join(parts)
    literal = not (GLOB_CHARS & set(stripped))
    for match in main.glob(stripped) if stripped else [main]:
        if match.is_file():
            yield match
        elif match.is_dir() and (recursive or literal):
            yield from (child for child in match.rglob("*") if child.is_file())


def _matches(main: Path, patterns: Sequence[str]) -> dict[str, Path]:
    found: dict[str, Path] = {}
    prefix = f"{main}/"
    for pattern in patterns:
        for source in _expand(main, pattern):
            rel = str(source).removeprefix(prefix)
            if rel == ".git" or rel.startswith(".git/"):
                continue
            found.setdefault(rel, source)
    return found


def resolve(project: Project, config: ProjectConfig) -> list[ManifestEntry]:
    """Expand the manifest into the files under main/ that main/ does not track."""
    main = project.main
    candidates = _matches(main, config.copy)
    for rel in _matches(main, config.exclude):
        candidates.pop(rel, None)
    entries = [ManifestEntry(rel, source) for rel, source in sorted(candidates.items())]
    return _untracked_in(entries, main)


def _untracked_in(
    entries: Sequence[ManifestEntry],
    checkout: Path,
) -> list[ManifestEntry]:
    """Return the ``entries`` that the worktree at ``checkout`` does not track."""
    tracked = git.tracked(checkout, [entry.rel for entry in entries])
    return [entry for entry in entries if entry.rel not in tracked]


def _copyable_to(
    entries: Sequence[ManifestEntry],
    dest: Path,
) -> list[ManifestEntry]:
    """Return the ``entries`` that ``dest`` does not track and that land inside it."""
    root = dest.resolve()
    return [
        entry
        for entry in _untracked_in(entries, dest)
        if (dest / entry.rel).parent.resolve().is_relative_to(root)
    ]


def copy(entries: Sequence[ManifestEntry], dest: Path) -> list[ManifestEntry]:
    """Copy the ``entries`` that ``dest`` does not track into it; return those."""
    untracked = _copyable_to(entries, dest)
    write(untracked, dest)
    return untracked


def write(entries: Sequence[ManifestEntry], dest: Path) -> None:
    """Copy ``entries`` into ``dest``, keeping permissions and creating parents.

    An existing file or symlink at the target is replaced, read-only ones included.
    """
    for entry in entries:
        target = dest / entry.rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.unlink(missing_ok=True)
        shutil.copy2(entry.source, target)


def diff(entries: Sequence[ManifestEntry], dest: Path) -> list[ManifestChange]:
    """Return the entries ``dest`` does not track whose copy there is new or differs."""
    changes: list[ManifestChange] = []
    for entry in _copyable_to(entries, dest):
        target = dest / entry.rel
        if not target.exists():
            changes.append(ManifestChange(entry, ManifestChangeState.NEW))
        elif not filecmp.cmp(entry.source, target, shallow=False):
            changes.append(ManifestChange(entry, ManifestChangeState.DIFFERS))
    return changes
