#!/usr/bin/env python3

# Copyright (c) 2026 fg-lab-404
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Run ``ty check`` across the project while excluding untracked git paths.

Every command-line argument is forwarded to ``ty check``. Untracked paths
reported by ``git ls-files --others --exclude-standard`` (collapsed to
top-level untracked directories) are passed via ``--exclude`` before forwarded
arguments, so whole-project type checking covers tracked and staged files
without scanning untracked files on disk.

When git is unavailable or the target directory is outside a git repository,
``ty check`` runs with the forwarded arguments alone.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# ``ty --exclude`` uses portable globs that reject unescaped spaces,
# punctuation (e.g. `#`, `{`, `(`, `@`), and `..`-prefixed segments, and treat
# `*`, `?`, `[`, `]`, `!` as glob syntax. Escaping `.` prevents `..` rejections
# while still matching literal dots; backslash cannot be escaped in portable
# globs, so it maps to `?`.
_UNSAFE_GLOB_CHAR = re.compile(r"[^A-Za-z0-9_/-]")
_WINDOWS_DRIVE_PREFIX_LEN = 2
_GIT = shutil.which("git")


def escape_ty_glob(path: str) -> str:
    r"""Return a ``ty --exclude`` portable glob matching ``path`` literally.

    Example:
        escape_ty_glob("tmp/a b.py") -> "tmp/a\\ b\\.py"

    """
    prefix = ""
    if (
        os.name == "nt"
        and len(path) >= _WINDOWS_DRIVE_PREFIX_LEN
        and path[0].isalpha()
        and path[1] == ":"
    ):
        prefix, path = path[:2], path[2:]
    escaped = _UNSAFE_GLOB_CHAR.sub(
        lambda match: "?" if match.group(0) == "\\" else f"\\{match.group(0)}",
        path,
    )
    return prefix + escaped


def untracked_paths(project_arg: str | None = None) -> list[str]:
    """Return untracked, non-gitignored paths formatted for ``ty --exclude``.

    Resolves the git repository root for ``project_arg`` (or the current
    working directory when omitted). Paths are returned relative to the current
    directory when already at the repository root without ``project_arg``, and
    as absolute paths anchored to the project's base directory otherwise.
    Entire untracked directories collapse to a single trailing-slash entry, and
    non-UTF-8 filenames are omitted because ``ty`` requires valid UTF-8 CLI
    arguments.

    Returns an empty list when git is unavailable or the target lies outside a
    git repository.
    """
    if _GIT is None:
        return []
    target_dir = Path.cwd() if project_arg is None else Path(project_arg)
    repo_root = _git_toplevel(target_dir)
    if repo_root is None:
        return []

    command = [
        _GIT,
        "-C",
        str(repo_root),
        "ls-files",
        "-z",
        "--others",
        "--exclude-standard",
        "--directory",
        "--no-empty-directory",
    ]
    result = _run_git(command)
    if result is None or result.returncode != 0:
        return []

    entries = [
        entry
        for entry in result.stdout.split("\x00")
        if entry and _is_valid_utf8(entry)
    ]
    if not entries:
        return []

    exclude_base = _resolve_exclude_base(project_arg, repo_root)
    if project_arg is None and exclude_base == Path.cwd():
        return entries
    base_prefix = exclude_base.as_posix().rstrip("/")
    return [f"{base_prefix}/{entry}" for entry in entries]


def _extract_project_arg(argv: list[str]) -> str | None:
    """Return the last ``--project`` option value before ``--``, or ``None``."""
    project: str | None = None
    index = 0
    while index < len(argv):
        arg = argv[index]
        if arg == "--":
            break
        if arg == "--project":
            if index + 1 < len(argv):
                project = argv[index + 1] or None
                index += 2
                continue
            break
        if arg.startswith("--project="):
            project = arg.removeprefix("--project=") or None
        index += 1
    return project


def _git_toplevel(target_dir: Path) -> Path | None:
    """Return the canonical git repository root for ``target_dir``, or ``None``."""
    if _GIT is None:
        return None
    result = _run_git(
        [_GIT, "-C", str(target_dir), "rev-parse", "--show-toplevel"],
    )
    if result is None or result.returncode != 0:
        return None
    toplevel = result.stdout.strip()
    if not toplevel or not _is_valid_utf8(toplevel):
        return None
    return Path(toplevel)


def _normalize_absolute(path: Path) -> Path:
    """Make ``path`` absolute and collapse ``.``/``..`` without resolving symlinks."""
    absolute = path if path.is_absolute() else Path.cwd() / path
    parts: list[str] = []
    for part in absolute.parts:
        if part == ".":
            continue
        if part == "..":
            if len(parts) > 1:
                parts.pop()
            continue
        parts.append(part)
    return Path(*parts)


def _resolve_exclude_base(project_arg: str | None, repo_root: Path) -> Path:
    """Return the path prefix ``ty`` matches ``--exclude`` patterns against.

    ``ty`` resolves ``--project`` literally without dereferencing symlinks
    (such as ``/var`` -> ``/private/var`` on macOS), so preserve the logical
    prefix of ``project_arg`` when it maps cleanly onto ``repo_root``.
    """
    if project_arg is None:
        return repo_root
    logical_target = _normalize_absolute(Path(project_arg))
    resolved_target = logical_target.resolve()
    try:
        rel = resolved_target.relative_to(repo_root)
    except ValueError:
        return repo_root
    if rel == Path():
        return logical_target
    if logical_target.parts[-len(rel.parts) :] == rel.parts:
        return logical_target.parents[len(rel.parts) - 1]
    return repo_root


def _is_valid_utf8(path: str) -> bool:
    """Return whether ``path`` contains only valid UTF-8 characters."""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _run_git(command: list[str]) -> subprocess.CompletedProcess[str] | None:
    """Run a read-only git command, retrying once without global/system config.

    Returns ``None`` if git cannot be executed.
    """
    isolated_env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    result: subprocess.CompletedProcess[str] | None = None
    for env in (None, isolated_env):
        try:
            # ``command`` invokes the resolved git binary with fixed read-only
            # flags; nothing is shell-parsed.
            result = subprocess.run(  # noqa: S603
                command,
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="surrogateescape",
                check=False,
            )
        except OSError:
            return None
        if result.returncode == 0:
            return result
    return result


def _find_ty() -> str | None:
    """Locate the ``ty`` executable, preferring the active Python environment."""
    return shutil.which("ty", path=str(Path(sys.executable).parent)) or shutil.which(
        "ty",
    )


def main(argv: list[str] | None = None) -> int:
    """Execute ``ty check`` excluding untracked paths and return its exit code."""
    ty = _find_ty()
    if ty is None:
        sys.stderr.write("error: ty executable not found\n")
        return 1

    forwarded = list(sys.argv[1:] if argv is None else argv)
    project_arg = _extract_project_arg(forwarded)
    exclude_args = [
        f"--exclude={escape_ty_glob(path)}" for path in untracked_paths(project_arg)
    ]
    try:
        # ``ty`` is resolved from the environment and ``exclude_args`` are
        # option values; nothing is shell-parsed.
        result = subprocess.run(  # noqa: S603
            [ty, "check", *exclude_args, *forwarded],
            check=False,
        )
    except OSError as exc:
        sys.stderr.write(f"error: failed to run ty: {exc}\n")
        return 1
    return result.returncode


if __name__ == "__main__":
    sys.exit(main())
