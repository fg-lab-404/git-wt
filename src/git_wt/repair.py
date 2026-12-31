# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Rename a git-wt project and repair worktree links, task configs, and PR/MR URLs."""

import contextlib
import errno
import os
import stat
import tempfile
from collections.abc import Callable, Generator, Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from git_wt import change_requests, console, providers, shell, task, worktree
from git_wt.config import ProjectConfig, load_project_config
from git_wt.errors import (
    ConfigError,
    GitWtError,
    LockTimeoutError,
    NotAProjectError,
)
from git_wt.external_clis import git
from git_wt.locking import lock_path, project_lock, task_lock
from git_wt.log import logger
from git_wt.project import (
    GITDIR_PREFIX,
    MAIN_DIR,
    WORKTREES_DIR,
    Project,
    WorktreeAdminEntry,
    canonical_path_on_disk,
    canonical_root,
    comparable_path,
    find_project,
    is_managed_project_root,
    moved_root_from_backlink,
    nearest_existing_parent,
    owned_by_other_live_project,
    read_admin_gitdir,
    read_gitdir_pointer,
    read_gitdir_pointer_info,
    root_from_worktree_admin,
    same_file,
    worktree_admin_entries,
)
from git_wt.providers import RemoteRepository, RepoProvider
from git_wt.task import TASK_CONFIG, Task

PR_REDIRECT_TIMEOUT = 10.0
REDIRECT_WORKERS = 4
MAX_LOCK_RETRIES = 5
LIVE_CHECKOUT_CONFLICT = "worktree link points to another live checkout; skipped"


class _NonRegularLinkError(OSError):
    """Raised when a worktree link path is a symlink or non-regular file."""


@dataclass(frozen=True)
class RenamedTaskWorktree:
    """A task folder worktree renamed to match its project's new folder name."""

    old_path: Path
    new_path: Path


@dataclass(frozen=True)
class ProjectRepairResult:
    """What ``repair_project`` changed and any non-fatal warnings it hit."""

    worktrees_repaired: int = 0
    root_updated: bool = False
    tasks_updated: tuple[Path, ...] = ()
    task_worktrees_renamed: tuple[RenamedTaskWorktree, ...] = ()
    pr_urls_updated: tuple[tuple[str, str], ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        """Return whether repair modified any link, config, folder, or PR/MR URL."""
        return bool(
            self.worktrees_repaired
            or self.root_updated
            or self.tasks_updated
            or self.task_worktrees_renamed
            or self.pr_urls_updated,
        )

    def report(self) -> None:
        """Print each change this repair applied and any non-fatal warnings."""
        if self.worktrees_repaired:
            console.ok(f"Repaired {self.worktrees_repaired} worktree(s)")
        for renamed in self.task_worktrees_renamed:
            console.ok(
                f"Renamed task worktree {console.tilde_path(renamed.old_path)} "
                f"to {renamed.new_path.name}",
            )
        for task_path in self.tasks_updated:
            console.ok(f"Updated task config in {console.tilde_path(task_path)}")
        for branch, url in self.pr_urls_updated:
            parsed = change_requests.parse_url(url)
            noun = parsed.terms.noun if parsed is not None else "pull request"
            console.ok(f"Updated {noun} URL for {branch} to {url}")
        for warning in self.warnings:
            console.warn(warning)


@dataclass(frozen=True)
class TaskRepairResult:
    """What ``repair_task_folder`` changed and any non-fatal warnings it hit."""

    repaired: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def changed(self) -> bool:
        """Return whether any worktree link in the task folder was repaired."""
        return bool(self.repaired)


@dataclass(frozen=True)
class RenameResult:
    """Outcome of ``rename_project``."""

    old_root: Path
    new_root: Path
    moved_cwd: Path | None
    repair: ProjectRepairResult


@dataclass(frozen=True)
class _InternalMember:
    """A worktree found under ``worktrees/`` with its matched admin entry."""

    admin: WorktreeAdminEntry
    worktree_path: Path


@dataclass(frozen=True)
class _ExternalMember:
    """An external worktree referenced by ``main/.git/worktrees/*``."""

    admin: WorktreeAdminEntry
    worktree_path: Path
    exists: bool
    member_of: Task | None


@dataclass(frozen=True)
class _UnresolvedAdmin:
    """An external admin entry needing a second-pass fallback probe."""

    admin: WorktreeAdminEntry
    primary: Path
    used_old: bool
    primary_foreign: bool


@dataclass(frozen=True)
class _Discovery:
    """Worktrees, task folders, and root state discovered before running repair."""

    old_root: Path | None
    internal: tuple[_InternalMember, ...]
    external: tuple[_ExternalMember, ...]
    recorded_root: Path | None = None
    recorded_root_checked: bool = False
    warnings: tuple[str, ...] = ()

    @property
    def tasks(self) -> tuple[Task, ...]:
        """Return unique affected task folders sorted by path."""
        by_path: dict[Path, Task] = {}
        for member in self.external:
            if member.member_of is not None:
                by_path[canonical_root(member.member_of.path)] = member.member_of
        return tuple(by_path[key] for key in sorted(by_path))


@dataclass(frozen=True)
class _InternalScanContext:
    """Immutable state shared while validating internal worktree candidates."""

    current_root: Path
    old_root: Path | None
    worktrees_dir: Path
    admins: dict[str, WorktreeAdminEntry]


def _recorded_is_other_live_checkout(
    recorded: Path,
    admin_path: Path,
    dot_git: Path,
    *,
    expected_backlink: Path | None = None,
) -> bool:
    """Return whether ``recorded`` is another live checkout owned by ``admin_path``."""
    if same_file(recorded, dot_git):
        return False
    recorded_backlink = read_gitdir_pointer(recorded)
    if recorded_backlink is None:
        return False
    if same_file(recorded_backlink, admin_path):
        return True
    return (
        expected_backlink is not None
        and recorded_backlink == expected_backlink
        and not owned_by_other_live_project(recorded_backlink, recorded, admin_path)
    )


def _expected_internal_worktree_path(
    current_root: Path,
    recorded_dot_git: Path,
    extracted_root: Path,
) -> Path | None:
    """Return the expected path under ``current_root/worktrees``."""
    if recorded_dot_git.name != ".git":
        return None
    old_worktrees = comparable_path(extracted_root / WORKTREES_DIR)
    wt_path = recorded_dot_git.parent
    if not wt_path.is_relative_to(old_worktrees):
        return None
    rel = wt_path.relative_to(old_worktrees)
    return comparable_path(current_root / WORKTREES_DIR / rel)


def _select_internal_member(
    current_root: Path,
    admin: WorktreeAdminEntry,
    candidates: Sequence[tuple[Path, Path]],
    warnings: list[str],
) -> tuple[_InternalMember, Path] | None:
    """Pick the unique internal worktree for ``admin`` and warn on duplicates."""
    if len(candidates) == 1:
        wt_path, extracted = candidates[0]
        return _InternalMember(admin, wt_path), extracted
    recorded = admin.resolved_gitdir()
    matched = [
        (wt_path, extracted)
        for wt_path, extracted in candidates
        if (
            expected := _expected_internal_worktree_path(
                current_root,
                recorded,
                extracted,
            )
        )
        is not None
        and (comparable_path(wt_path) == expected or same_file(wt_path, expected))
    ]
    if len(matched) == 1:
        chosen_path, chosen_root = matched[0]
        for wt_path, _ in candidates:
            if wt_path != chosen_path:
                warnings.append(f"{wt_path.name}: {LIVE_CHECKOUT_CONFLICT}")
        return _InternalMember(admin, chosen_path), chosen_root
    for wt_path, _ in candidates:
        warnings.append(f"{wt_path.name}: {LIVE_CHECKOUT_CONFLICT}")
    return None


def _recorded_matches_internal_origin(
    recorded: Path,
    dot_git: Path,
    extracted: Path,
    context: _InternalScanContext,
) -> bool:
    """Return whether ``recorded`` originates under ``worktrees/`` for ``extracted``."""
    if same_file(recorded, dot_git):
        return True
    if recorded.parent.is_relative_to(comparable_path(extracted / WORKTREES_DIR)):
        return True
    return (
        extracted == context.current_root
        and context.old_root is not None
        and recorded.parent.is_relative_to(
            comparable_path(context.old_root / WORKTREES_DIR),
        )
    )


def _match_internal_candidate(
    wt_path: Path,
    context: _InternalScanContext,
    warnings: list[str],
) -> tuple[str, Path, Path] | None:
    """Return ``(admin_name, canonical_wt, extracted_root)`` if ``wt_path`` matches."""
    dot_git = wt_path / ".git"
    pointer = read_gitdir_pointer(dot_git)
    admin = context.admins.get(pointer.name) if pointer is not None else None
    extracted = (
        root_from_worktree_admin(pointer, admin.name)
        if pointer is not None and admin is not None
        else None
    )
    if (
        pointer is None
        or admin is None
        or extracted is None
        or owned_by_other_live_project(pointer, dot_git, admin.path)
    ):
        return None
    if (
        context.old_root is not None
        and extracted != context.current_root
        and extracted != comparable_path(context.old_root)
    ):
        return None
    recorded = admin.resolved_gitdir()
    origin_matches = _recorded_matches_internal_origin(
        recorded,
        dot_git,
        extracted,
        context,
    )
    expected_backlink = pointer if extracted != context.current_root else None
    if _recorded_is_other_live_checkout(
        recorded,
        admin.path,
        dot_git,
        expected_backlink=expected_backlink,
    ):
        if (
            extracted == context.current_root
            or origin_matches
            or read_gitdir_pointer(recorded) == pointer
        ):
            warnings.append(f"{wt_path.name}: {LIVE_CHECKOUT_CONFLICT}")
        return None
    if not origin_matches:
        return None
    return admin.name, canonical_root(wt_path), extracted


def _discover_internal_worktrees(
    project: Project,
    context: _InternalScanContext,
    warnings: list[str],
) -> tuple[list[_InternalMember], Path | None]:
    """Walk ``worktrees/`` without entering checkouts; return matched members."""
    if not project.worktrees_dir.is_dir() or not context.admins:
        return [], None
    candidates_by_admin: dict[str, list[tuple[Path, Path]]] = {}
    for dirpath, dirnames, filenames in os.walk(project.worktrees_dir):
        if ".git" in dirnames:
            # Full repository clone under worktrees/: do not descend into it.
            dirnames[:] = []
            continue
        if ".git" not in filenames:
            dirnames.sort()
            continue
        dirnames[:] = []
        matched = _match_internal_candidate(Path(dirpath), context, warnings)
        if matched is not None:
            admin_name, canonical_wt, extracted = matched
            candidates_by_admin.setdefault(admin_name, []).append(
                (canonical_wt, extracted),
            )
    found: list[_InternalMember] = []
    inferred_old_root: Path | None = None
    for admin_name, candidates in candidates_by_admin.items():
        selected = _select_internal_member(
            context.current_root,
            context.admins[admin_name],
            candidates,
            warnings,
        )
        if selected is None:
            continue
        member, extracted = selected
        found.append(member)
        if inferred_old_root is None and extracted != context.current_root:
            inferred_old_root = extracted
    return found, inferred_old_root


def _task_at_recording_warning(
    folder: Path,
    warnings: list[str] | None = None,
) -> Task | None:
    """Return ``task.task_at(folder)``, recording any ``ConfigError`` as a warning."""
    try:
        return task.task_at(folder)
    except ConfigError as exc:
        if warnings is not None:
            msg = f"could not read task config in {console.tilde_path(folder)}: {exc}"
            if msg not in warnings:
                warnings.append(msg)
        return None


def _task_lists_project(
    member_of: Task | None,
    current_root: Path,
    old_root: Path | None,
) -> Task | None:
    """Keep ``member_of`` only if its config lists ``current_root`` or ``old_root``."""
    if member_of is None:
        return None
    watched = {current_root}
    if old_root is not None:
        watched.add(comparable_path(old_root))
    if any(comparable_path(p) in watched for p in member_of.projects):
        return member_of
    return None


def _is_foreign_worktree(
    backlink: Path,
    dot_git: Path,
    admin: WorktreeAdminEntry,
    current_root: Path,
    old_root: Path | None,
) -> bool:
    """Return whether ``dot_git`` belongs to a different project than ``admin``."""
    backlink_root = root_from_worktree_admin(backlink, admin.name)
    if backlink_root is None:
        return True
    if backlink_root == current_root:
        return False
    if old_root is not None and backlink_root != comparable_path(old_root):
        return True
    return owned_by_other_live_project(backlink, dot_git, admin.path)


def _is_internal_path(
    wt_path: Path,
    worktrees_dir: Path,
    old_root: Path | None,
) -> bool:
    """Return whether ``wt_path`` lives under current or previous ``worktrees/``."""
    if wt_path.is_relative_to(worktrees_dir):
        return True
    if old_root is None:
        return False
    return wt_path.is_relative_to(comparable_path(old_root / WORKTREES_DIR))


def _primary_external_dot_git(
    admin: WorktreeAdminEntry,
    old_root: Path | None,
) -> tuple[Path, bool]:
    """Return ``(dot_git, used_old_root)`` for the first place to probe ``admin``."""
    if old_root is not None and not Path(admin.raw_gitdir).is_absolute():
        old_admin = old_root / MAIN_DIR / ".git" / WORKTREES_DIR / admin.name
        return admin.resolved_gitdir(old_admin), True
    return admin.resolved_gitdir(), False


def _fallback_relative_dot_git(
    entry: _UnresolvedAdmin,
    old_root: Path | None,
) -> Path | None:
    """Return the alternate relative resolution for ``entry``, or ``None``."""
    if Path(entry.admin.raw_gitdir).is_absolute():
        return None
    if entry.used_old:
        return entry.admin.resolved_gitdir()
    if old_root is None:
        return None
    old_admin = old_root / MAIN_DIR / ".git" / WORKTREES_DIR / entry.admin.name
    return entry.admin.resolved_gitdir(old_admin)


def _resolve_unresolved_external(
    entry: _UnresolvedAdmin,
    current_root: Path,
    old_root: Path | None,
    warnings: list[str],
) -> tuple[Path, bool, Task | None]:
    """Resolve an external admin entry not matched on the first pass."""
    alternate = _fallback_relative_dot_git(entry, old_root)
    if alternate is not None:
        alt_backlink = read_gitdir_pointer(alternate)
        if alt_backlink is not None:
            if not _is_foreign_worktree(
                alt_backlink,
                alternate,
                entry.admin,
                current_root,
                old_root,
            ):
                return (
                    alternate,
                    True,
                    _task_at_recording_warning(alternate.parent.parent, warnings),
                )
        elif not entry.used_old:
            alt_task = _task_at_recording_warning(alternate.parent.parent, warnings)
            if alt_task is not None:
                return alternate, False, alt_task
        else:
            if not entry.primary_foreign:
                primary_task = _task_at_recording_warning(
                    entry.primary.parent.parent,
                    warnings,
                )
                if primary_task is not None:
                    return entry.primary, False, primary_task
            alt_task = _task_at_recording_warning(alternate.parent.parent, warnings)
            if alt_task is not None:
                return alternate, False, alt_task
    if entry.primary_foreign:
        return entry.primary, False, None
    return (
        entry.primary,
        False,
        _task_at_recording_warning(entry.primary.parent.parent, warnings),
    )


def _collect_direct_external_members(
    admins: Iterable[WorktreeAdminEntry],
    worktrees_dir: Path,
    current_root: Path,
    old_root: Path | None,
    warnings: list[str],
) -> tuple[list[_ExternalMember], list[_UnresolvedAdmin], Path | None]:
    """First pass over non-internal admins: match existing owned worktrees."""
    members: list[_ExternalMember] = []
    unresolved: list[_UnresolvedAdmin] = []
    for admin in admins:
        primary, used_old = _primary_external_dot_git(admin, old_root)
        backlink = read_gitdir_pointer(primary)
        if backlink is None:
            unresolved.append(
                _UnresolvedAdmin(
                    admin,
                    primary,
                    used_old=used_old,
                    primary_foreign=False,
                ),
            )
            continue
        if _is_foreign_worktree(backlink, primary, admin, current_root, old_root):
            if not Path(admin.raw_gitdir).is_absolute():
                unresolved.append(
                    _UnresolvedAdmin(
                        admin,
                        primary,
                        used_old=used_old,
                        primary_foreign=True,
                    ),
                )
            continue
        wt_path = primary.parent
        if _is_internal_path(wt_path, worktrees_dir, old_root):
            continue
        if old_root is None:
            old_root = moved_root_from_backlink(
                backlink,
                admin.name,
                current_root,
                expected_admin=admin.path,
            )
        members.append(
            _ExternalMember(
                admin=admin,
                worktree_path=canonical_root(wt_path),
                exists=True,
                member_of=_task_at_recording_warning(wt_path.parent, warnings),
            ),
        )
    return members, unresolved, old_root


def _build_external_members(
    admins: Iterable[WorktreeAdminEntry],
    worktrees_dir: Path,
    current_root: Path,
    old_root: Path | None,
    warnings: list[str],
) -> tuple[list[_ExternalMember], Path | None]:
    """Classify non-internal admin entries into owned external/task members."""
    members, unresolved, old_root = _collect_direct_external_members(
        admins,
        worktrees_dir,
        current_root,
        old_root,
        warnings,
    )
    for entry in unresolved:
        dot_git, exists, member_of = _resolve_unresolved_external(
            entry,
            current_root,
            old_root,
            warnings,
        )
        wt_path = dot_git.parent
        if _is_internal_path(wt_path, worktrees_dir, old_root):
            continue
        if not exists:
            member_of = _task_lists_project(member_of, current_root, old_root)
        if not exists and member_of is None:
            continue
        members.append(
            _ExternalMember(
                admin=entry.admin,
                worktree_path=canonical_root(wt_path) if exists else wt_path,
                exists=exists,
                member_of=member_of,
            ),
        )
    return members, old_root


def _discover(project: Project, old_root: Path | None) -> _Discovery:
    """Collect ``project``'s internal worktrees, external worktrees, and tasks."""
    current_root = canonical_root(project.root)
    stored = project.recorded_root()
    if (
        old_root is None
        and stored is not None
        and comparable_path(stored) != current_root
    ):
        old_root = stored
    admins = worktree_admin_entries(project)
    worktrees_dir = current_root / WORKTREES_DIR
    warnings: list[str] = []
    scan_context = _InternalScanContext(
        current_root=current_root,
        old_root=old_root,
        worktrees_dir=worktrees_dir,
        admins=admins,
    )
    internal, inferred_old = _discover_internal_worktrees(
        project,
        scan_context,
        warnings,
    )
    old_root = old_root or inferred_old
    internal_names = {member.admin.name for member in internal}
    remaining = [admin for name, admin in admins.items() if name not in internal_names]
    external, old_root = _build_external_members(
        remaining,
        worktrees_dir,
        current_root,
        old_root,
        warnings,
    )
    return _Discovery(
        old_root=old_root,
        internal=tuple(internal),
        external=tuple(external),
        recorded_root=stored,
        recorded_root_checked=True,
        warnings=tuple(warnings),
    )


def _discover_tasks_for_lock(project: Project, current_root: Path) -> tuple[Task, ...]:
    """Find affected task folders from ``main/.git/worktrees/*`` directly."""
    worktrees_dir = comparable_path(project.worktrees_dir)
    by_path: dict[Path, Task] = {}
    for admin in worktree_admin_entries(project).values():
        dot_git = admin.resolved_gitdir()
        wt_path = dot_git.parent
        if wt_path.is_relative_to(worktrees_dir):
            continue
        backlink = read_gitdir_pointer(dot_git)
        if backlink is not None and _is_foreign_worktree(
            backlink,
            dot_git,
            admin,
            current_root,
            None,
        ):
            continue
        member_of = _task_at_recording_warning(wt_path.parent)
        if member_of is None:
            continue
        if backlink is not None or _task_lists_project(member_of, current_root, None):
            by_path[canonical_root(member_of.path)] = member_of
    return tuple(by_path[key] for key in sorted(by_path))


def _format_link_target(target: Path, base: Path, *, relative: bool) -> str:
    """Return ``target`` formatted relative to ``base`` or as an absolute path."""
    if relative:
        return Path(os.path.relpath(target, base)).as_posix()
    return str(target)


def _non_regular_warning(label: str, path: Path) -> str:
    """Return a warning when a worktree link path is a symlink or non-regular file."""
    shown = console.tilde_path(path)
    return f"{label}: worktree link {shown} is not a regular file; skipped"


def _raise_if_non_regular(path: Path, exc: OSError) -> None:
    """Raise ``_NonRegularLinkError`` when ``exc`` reflects a non-regular file."""
    if exc.errno in {errno.ELOOP, errno.EISDIR}:
        msg = f"refusing non-regular file: {path}"
        raise _NonRegularLinkError(exc.errno, msg, str(path)) from exc
    if exc.errno in {errno.ENXIO, errno.EOPNOTSUPP}:
        try:
            mode = path.lstat().st_mode
        except OSError:
            return
        if not stat.S_ISREG(mode):
            msg = f"refusing non-regular file: {path}"
            raise _NonRegularLinkError(exc.errno, msg, str(path)) from exc


def _read_regular_text(path: Path) -> str | None:
    """Read UTF-8 text from ``path``; refuse symlinks and non-regular files.

    Returns ``None`` when ``path`` is missing or invalid UTF-8. Raises
    ``_NonRegularLinkError`` for symlinks or non-regular files, and propagates
    other ``OSError`` failures such as permission denied.
    """
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in {errno.ENOENT, errno.ENOTDIR}:
            return None
        _raise_if_non_regular(path, exc)
        raise
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            msg = f"refusing non-regular file: {path}"
            raise _NonRegularLinkError(errno.EINVAL, msg, str(path))
        with os.fdopen(fd, encoding="utf-8") as handle:
            fd = -1
            return handle.read()
    except UnicodeDecodeError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)


def _open_writable_regular_mode(path: Path) -> int:
    """Verify ``path`` is an existing writable regular file and return its mode."""
    flags = os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        _raise_if_non_regular(path, exc)
        raise
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            msg = f"refusing to overwrite non-regular file: {path}"
            raise _NonRegularLinkError(errno.EINVAL, msg, str(path))
        return stat.S_IMODE(st.st_mode)
    finally:
        os.close(fd)


def _write_regular_text(path: Path, text: str) -> None:
    """Atomically replace existing regular file ``path`` without following symlinks."""
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        msg = f"{path}: cannot write non-UTF-8 path into worktree link"
        raise GitWtError(msg) from exc
    mode = _open_writable_regular_mode(path)
    tmp_fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        os.fchmod(tmp_fd, mode)
        with os.fdopen(tmp_fd, "wb") as handle:
            tmp_fd = -1
            handle.write(data)
        tmp_path.replace(path)
    except BaseException:
        if tmp_fd >= 0:
            with contextlib.suppress(OSError):
                os.close(tmp_fd)
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _parse_gitdir_pointer(text: str, wt_path: Path) -> tuple[Path, bool] | None:
    """Parse a worktree ``.git`` file's text into ``(resolved_target, is_relative)``."""
    lines = text.splitlines()
    if not lines:
        return None
    first_line = lines[0].strip()
    if not first_line.startswith(GITDIR_PREFIX):
        return None
    raw = first_line.removeprefix(GITDIR_PREFIX).strip()
    if not raw:
        return None
    raw_path = Path(raw)
    return comparable_path(wt_path / raw_path), not raw_path.is_absolute()


def _rollback_gitdir(
    gitdir_update: tuple[Path, str, str],
) -> OSError | GitWtError | None:
    """Restore ``gitdir`` after a failed ``.git`` write; return any rollback error."""
    try:
        _write_regular_text(gitdir_update[0], gitdir_update[1])
    except (OSError, GitWtError) as exc:
        logger.warning("could not roll back %s: %s", gitdir_update[0], exc)
        return exc
    return None


def _commit_worktree_link(
    label: str,
    gitdir_update: tuple[Path, str, str] | None,
    dot_git_update: tuple[Path, str] | None,
) -> tuple[bool, str | None]:
    """Write updated link files, rolling back ``gitdir`` if ``.git`` fails."""
    wrote_gitdir = False
    try:
        if gitdir_update is not None:
            _write_regular_text(gitdir_update[0], gitdir_update[2])
            wrote_gitdir = True
        if dot_git_update is not None:
            _write_regular_text(dot_git_update[0], dot_git_update[1])
    except _NonRegularLinkError as exc:
        if wrote_gitdir and gitdir_update is not None:
            rollback_err = _rollback_gitdir(gitdir_update)
            if rollback_err is not None:
                raise rollback_err from exc
        bad = Path(exc.filename) if exc.filename else Path(label)
        return False, _non_regular_warning(label, bad)
    except BaseException:
        if wrote_gitdir and gitdir_update is not None:
            _rollback_gitdir(gitdir_update)
        raise
    return True, None


def _write_worktree_link(admin_path: Path, wt_path: Path) -> tuple[bool, str | None]:
    """Point ``admin_path/gitdir`` and ``wt_path/.git`` at each other.

    ``wt_path`` must already be canonical (from ``canonical_root``). Preserves
    relative vs absolute path format in each file. Returns ``(changed, warning)``.
    """
    canonical_admin = canonical_root(admin_path)
    gitdir_file = canonical_admin / "gitdir"
    dot_git = wt_path / ".git"
    try:
        raw_gitdir_text = _read_regular_text(gitdir_file)
        raw_dot_git_text = _read_regular_text(dot_git)
    except _NonRegularLinkError as exc:
        bad = Path(exc.filename) if exc.filename else dot_git
        return False, _non_regular_warning(wt_path.name, bad)
    if raw_gitdir_text is None or raw_dot_git_text is None:
        return False, None
    raw_gitdir = raw_gitdir_text.strip()
    info = _parse_gitdir_pointer(raw_dot_git_text, wt_path)
    if not raw_gitdir or info is None:
        return False, None
    raw_gitdir_path = Path(raw_gitdir)
    gitdir_update: tuple[Path, str, str] | None = None
    if comparable_path(canonical_admin / raw_gitdir_path) != dot_git:
        new_target = _format_link_target(
            dot_git,
            canonical_admin,
            relative=not raw_gitdir_path.is_absolute(),
        )
        gitdir_update = (gitdir_file, raw_gitdir_text, f"{new_target}\n")
    backlink, is_relative = info
    dot_git_update: tuple[Path, str] | None = None
    if backlink != canonical_admin:
        new_backlink = _format_link_target(
            canonical_admin,
            wt_path,
            relative=is_relative,
        )
        dot_git_update = (dot_git, f"{GITDIR_PREFIX} {new_backlink}\n")
    if gitdir_update is None and dot_git_update is None:
        return False, None
    return _commit_worktree_link(wt_path.name, gitdir_update, dot_git_update)


def _rewrite_missing_relative_gitdir(
    member: _ExternalMember,
) -> tuple[bool, str | None]:
    """Update a missing external worktree's relative ``gitdir`` after a move."""
    if Path(member.admin.raw_gitdir).is_absolute():
        return False, None
    expected_dot_git = comparable_path(member.worktree_path / ".git")
    if member.admin.resolved_gitdir() == expected_dot_git:
        return False, None
    gitdir_file = member.admin.path / "gitdir"
    try:
        if _read_regular_text(gitdir_file) is None:
            return False, None
        rel = _format_link_target(expected_dot_git, member.admin.path, relative=True)
        _write_regular_text(gitdir_file, f"{rel}\n")
    except _NonRegularLinkError as exc:
        bad = Path(exc.filename) if exc.filename else gitdir_file
        return False, _non_regular_warning(member.admin.name, bad)
    logger.info(
        "rewrote relative gitdir for missing worktree %s -> %s",
        member.admin.name,
        rel,
    )
    return True, None


def _rename_task_worktree(
    member: _ExternalMember,
    old_name: str,
    new_name: str,
) -> tuple[Path, RenamedTaskWorktree | None, str | None]:
    """Rename ``member``'s task subfolder from ``old_name`` to ``new_name`` when free.

    Returns ``(final_path, renamed_record_or_None, warning_or_None)``.
    """
    wt_path = member.worktree_path
    if not member.exists or member.member_of is None or old_name == new_name:
        return wt_path, None, None
    if wt_path.name != old_name:
        return wt_path, None, None
    dest = wt_path.parent / new_name
    if dest.is_symlink() or (
        dest.exists(follow_symlinks=False) and not same_file(wt_path, dest)
    ):
        warning = (
            f"kept {console.tilde_path(wt_path)}: "
            f"{console.tilde_path(dest)} already exists"
        )
        return wt_path, None, warning
    try:
        wt_path.rename(dest)
    except OSError as exc:
        warning = f"could not rename {console.tilde_path(wt_path)}: {exc.strerror}"
        return wt_path, None, warning
    final = canonical_root(dest)
    logger.info("renamed task worktree %s -> %s", wt_path, final)
    return final, RenamedTaskWorktree(wt_path, final), None


def _probe_repo_redirect(
    project: Project,
    provider: RepoProvider,
    current_repo: RemoteRepository,
    repo_key: tuple[str, str],
) -> tuple[tuple[str, str], bool, str | None]:
    """Query ``provider`` whether ``repo_key`` redirects to ``current_repo``."""
    host, repo_path = repo_key
    try:
        resolved = provider.resolve_repository_redirect(
            project.main,
            host,
            repo_path,
            timeout=PR_REDIRECT_TIMEOUT,
        )
    except GitWtError as exc:
        return (
            repo_key,
            False,
            f"could not check redirect for {host}/{repo_path}: {exc}",
        )
    return (
        repo_key,
        resolved is not None and resolved.identity == current_repo.identity,
        None,
    )


def _check_repo_redirects(
    project: Project,
    provider: RepoProvider,
    current_repo: RemoteRepository,
    mismatched: Sequence[change_requests.ChangeRequestCheckout],
) -> tuple[dict[tuple[str, str], bool], list[str]]:
    """Ask ``provider`` which mismatched repos redirect to ``current_repo``."""
    redirects: dict[tuple[str, str], bool] = {}
    to_check: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for checkout in mismatched:
        repo_key = checkout.url.identity
        if repo_key in seen:
            continue
        seen.add(repo_key)
        if repo_key[0] != current_repo.identity[0]:
            redirects[repo_key] = False
        else:
            to_check.append(repo_key)
    if len(to_check) == 1:
        outcomes = [_probe_repo_redirect(project, provider, current_repo, to_check[0])]
    elif to_check:
        with ThreadPoolExecutor(
            max_workers=min(len(to_check), REDIRECT_WORKERS),
        ) as pool:
            outcomes = list(
                pool.map(
                    lambda key: _probe_repo_redirect(
                        project,
                        provider,
                        current_repo,
                        key,
                    ),
                    to_check,
                ),
            )
    else:
        outcomes = []
    warnings: list[str] = []
    for repo_key, matches, warning in outcomes:
        redirects[repo_key] = matches
        if warning is not None:
            warnings.append(warning)
    return redirects, warnings


def _checkout_matches_project_id(
    checkout: change_requests.ChangeRequestCheckout,
    current_repo: RemoteRepository,
) -> bool:
    """Return whether ``checkout`` matches ``current_repo`` by host and project ID."""
    return (
        checkout.project_id is not None
        and current_repo.repo_id is not None
        and checkout.url.host == current_repo.identity[0]
        and checkout.project_id == current_repo.repo_id
    )


def _fetch_current_remote_repository(
    project: Project,
    candidates: Sequence[RepoProvider],
) -> tuple[tuple[RepoProvider, RemoteRepository] | None, str | None]:
    """Query ``candidates`` for the current repository; return (result, warning)."""
    warning: str | None = None

    def record_provider_lookup_warning(
        provider: RepoProvider,
        exc: GitWtError,
    ) -> None:
        nonlocal warning
        warning = f"{provider.terms.noun} URLs not checked: {exc}"

    resolved = providers.try_provider_with_fallback(
        candidates,
        lambda p: p.repository(project.main, timeout=PR_REDIRECT_TIMEOUT),
        on_error=record_provider_lookup_warning,
    )
    return resolved, warning


def _update_redirected_pr_urls(
    project: Project,
) -> tuple[list[tuple[str, str]], list[str]]:
    """Update ``git-wt-pr-url`` entries whose old repository moved or redirects here.

    Returns ``(updated_branch_url_pairs, warnings)``. Offline or unsupported
    repositories never fail repair.
    """
    cr_by_branch = worktree.change_request_checkouts(project)
    if not cr_by_branch:
        return [], []
    try:
        config = load_project_config(project, warn_unknown=False)
    except ConfigError:
        config = ProjectConfig()
    # Query only installed providers that match at least one recorded checkout.
    recorded_providers = {checkout.provider for checkout in cr_by_branch.values()}
    candidates = tuple(
        candidate
        for candidate in providers.resolve_optional_providers(project, config)
        if candidate.name in recorded_providers
    )
    if not candidates:
        return [], []
    resolved, repo_warning = _fetch_current_remote_repository(project, candidates)
    if resolved is None:
        return [], [repo_warning] if repo_warning is not None else []
    provider, current_repo = resolved
    # Find same-provider checkouts whose recorded URL differs from the current repo.
    mismatched = [
        checkout
        for checkout in cr_by_branch.values()
        if checkout.provider == provider.name
        and change_requests.parse_url(
            provider.change_request_url(current_repo, checkout.number),
        )
        != checkout.url
    ]
    if not mismatched:
        return [], []
    # Match moved projects directly by stored immutable project ID (GitLab).
    matched_by_id = frozenset(
        checkout
        for checkout in mismatched
        if _checkout_matches_project_id(checkout, current_repo)
    )
    # Probe repository redirects for remaining mismatched URLs (GitHub).
    needs_probe = [checkout for checkout in mismatched if checkout not in matched_by_id]
    redirects: dict[tuple[str, str], bool] = {}
    warnings: list[str] = []
    if needs_probe and provider.supports_repository_redirect:
        redirects, warnings = _check_repo_redirects(
            project,
            provider,
            current_repo,
            needs_probe,
        )
    # Rewrite git-wt-pr-url for every checkout confirmed to belong to this repo.
    updated: list[tuple[str, str]] = []
    for checkout in mismatched:
        if checkout not in matched_by_id and not redirects.get(
            checkout.url.identity,
            False,
        ):
            continue
        new_url = provider.change_request_url(current_repo, checkout.number)
        change_requests.record_checkout_url(project.main, checkout.branch, new_url)
        logger.info(
            "updated %s URL for %s -> %s",
            provider.terms.noun,
            checkout.branch,
            new_url,
        )
        updated.append((checkout.branch, new_url))
    return updated, warnings


@contextlib.contextmanager
def _lock_tasks_and_projects(
    tasks: Iterable[Task],
    projects: Iterable[Project],
) -> Generator[None]:
    """Acquire task locks before project locks, each group in deterministic order."""
    unique_tasks = sorted({canonical_path_on_disk(t.path) for t in tasks})
    unique_projects: dict[Path, Project] = {}
    for project in projects:
        unique_projects.setdefault(lock_path(project), project)
    with contextlib.ExitStack() as stack:
        for task_path in unique_tasks:
            stack.enter_context(task_lock(task_path))
        for lock_file in sorted(unique_projects):
            stack.enter_context(project_lock(unique_projects[lock_file]))
        yield


@contextlib.contextmanager
def _lock_project_with_tasks(
    project: Project,
    extra_projects: Sequence[Project],
    discover_tasks: Callable[[], tuple[Task, ...]],
) -> Generator[None]:
    """Acquire locks for ``project`` and every task attached to it, retrying on race."""
    tasks_to_lock = discover_tasks()
    projects = [project, *extra_projects]
    for _ in range(MAX_LOCK_RETRIES):
        locked_keys = {canonical_path_on_disk(t.path) for t in tasks_to_lock}
        with _lock_tasks_and_projects(tasks_to_lock, projects):
            current_tasks = discover_tasks()
            missing = [
                t
                for t in current_tasks
                if canonical_path_on_disk(t.path) not in locked_keys
            ]
            if not missing:
                yield
                return
            tasks_to_lock = (*tasks_to_lock, *missing)
    msg = f"task folders for {project.root} kept changing while acquiring locks"
    raise LockTimeoutError(msg)


def _apply_link_write(
    result: tuple[bool, str | None],
    warnings: list[str],
) -> int:
    """Record any non-fatal warning from a link write and return repaired delta."""
    changed, warning = result
    if warning is not None:
        warnings.append(warning)
    return int(changed)


def _repair_worktree_links(
    discovery: _Discovery,
    current_root: Path,
) -> tuple[int, list[RenamedTaskWorktree], list[str]]:
    """Rename free task checkouts and repair broken worktree links."""
    old_root = discovery.old_root
    warnings: list[str] = []
    renamed_tasks: list[RenamedTaskWorktree] = []
    repaired = sum(
        _apply_link_write(
            _write_worktree_link(member.admin.path, member.worktree_path),
            warnings,
        )
        for member in discovery.internal
    )
    for member in discovery.external:
        if not member.exists:
            repaired += _apply_link_write(
                _rewrite_missing_relative_gitdir(member),
                warnings,
            )
            continue
        final_path = member.worktree_path
        if old_root is not None:
            final_path, renamed, warning = _rename_task_worktree(
                member,
                old_root.name,
                current_root.name,
            )
            if warning is not None:
                warnings.append(warning)
            if renamed is not None:
                renamed_tasks.append(renamed)
        repaired += _apply_link_write(
            _write_worktree_link(member.admin.path, final_path),
            warnings,
        )
    if repaired:
        logger.info("repaired %d worktree(s) in %s", repaired, current_root)
    return repaired, renamed_tasks, warnings


def _update_task_configs(
    discovery: _Discovery,
    current_root: Path,
) -> tuple[list[Path], list[str]]:
    """Replace ``discovery.old_root`` with ``current_root`` in each affected task."""
    tasks_updated: list[Path] = []
    warnings: list[str] = []
    for member_task in discovery.tasks:
        try:
            if member_task.replace_project(discovery.old_root, current_root):
                tasks_updated.append(member_task.path)
                logger.info("updated project path in %s", member_task.config_path)
        except (ConfigError, GitWtError, OSError) as exc:
            warnings.append(f"could not update {member_task.config_path}: {exc}")
    return tasks_updated, warnings


def _execute_project_repair(
    project: Project,
    discovery: _Discovery,
    *,
    standalone_repaired: int = 0,
    extra_warnings: Sequence[str] = (),
) -> ProjectRepairResult:
    """Run the repair pipeline on ``project``; all required locks are held."""
    current_root = canonical_root(project.root)
    warnings = [*extra_warnings, *discovery.warnings]
    broken_count, renamed_tasks, link_warnings = _repair_worktree_links(
        discovery,
        current_root,
    )
    warnings.extend(link_warnings)
    tasks_updated, task_warnings = _update_task_configs(discovery, current_root)
    warnings.extend(task_warnings)

    stored = (
        discovery.recorded_root
        if discovery.recorded_root_checked
        else project.recorded_root()
    )
    root_updated = stored is None or comparable_path(stored) != current_root
    if root_updated:
        project.record_root()
        logger.info("recorded project root %s", current_root)

    pr_urls_updated, pr_warnings = _update_redirected_pr_urls(project)
    warnings.extend(pr_warnings)

    return ProjectRepairResult(
        worktrees_repaired=broken_count + standalone_repaired,
        root_updated=root_updated,
        tasks_updated=tuple(tasks_updated),
        task_worktrees_renamed=tuple(renamed_tasks),
        pr_urls_updated=tuple(pr_urls_updated),
        warnings=tuple(warnings),
    )


def _repair_standalone_worktree(checkout: Path) -> tuple[bool, str | None]:
    """Repair a moved standalone worktree at ``checkout``; caller holds project lock."""
    toplevel = canonical_root(git.toplevel(checkout))
    dot_git = toplevel / ".git"
    backlink = read_gitdir_pointer(dot_git)
    if backlink is None:
        return False, None
    recorded = read_admin_gitdir(backlink)
    if recorded is None or (
        recorded == dot_git and backlink == canonical_root(backlink)
    ):
        return False, None
    if _recorded_is_other_live_checkout(recorded, backlink, dot_git):
        return False, f"{toplevel.name}: {LIVE_CHECKOUT_CONFLICT}"
    changed, warning = _write_worktree_link(backlink, toplevel)
    if changed:
        logger.info("repaired standalone worktree %s", toplevel)
    return changed, warning


def repair_project(
    project: Project,
    *,
    old_root: Path | None = None,
    standalone_checkout: Path | None = None,
) -> ProjectRepairResult:
    """Repair ``project``'s worktree links, task configs, recorded root, and PR/MR URLs.

    With ``standalone_checkout``, also re-links that moved checkout under the
    project lock. Safe to run repeatedly; returns ``changed == False`` when
    everything is already up to date.
    """
    with _lock_project_with_tasks(
        project,
        (),
        lambda: _discover(project, old_root).tasks,
    ):
        standalone_repaired, standalone_warning = (
            _repair_standalone_worktree(standalone_checkout)
            if standalone_checkout is not None
            else (False, None)
        )
        locked_discovery = _discover(project, old_root)
        return _execute_project_repair(
            project,
            locked_discovery,
            standalone_repaired=int(standalone_repaired),
            extra_warnings=(
                (standalone_warning,) if standalone_warning is not None else ()
            ),
        )


def _match_task_project_for_relative_move(
    current: Task,
    child: Path,
    backlink: Path,
) -> Project | None:
    """Locate the intact project for a relative task worktree moved across paths."""
    inferred_root = root_from_worktree_admin(backlink, backlink.name)
    if inferred_root is None:
        return None
    admin_name = backlink.name
    candidates: list[Project] = []
    for root in current.projects:
        if not is_managed_project_root(root):
            continue
        candidate = Project(root)
        if candidate.root.name != inferred_root.name:
            continue
        recorded = read_admin_gitdir(
            candidate.main / ".git" / WORKTREES_DIR / admin_name,
        )
        if (
            recorded is not None
            and (not recorded.exists() or same_file(recorded, child / ".git"))
            and not recorded.parent.is_relative_to(
                comparable_path(candidate.worktrees_dir),
            )
            and recorded.parent.name == child.name
        ):
            candidates.append(candidate)
    return candidates[0] if len(candidates) == 1 else None


def _backlink_belongs_to_task(
    current: Task,
    backlink: Path,
    recorded: Path,
) -> bool:
    """Return whether ``backlink`` is a non-internal admin entry of a task project."""
    proj_root = root_from_worktree_admin(backlink, backlink.name)
    if proj_root is None or not is_managed_project_root(proj_root):
        return False
    candidate = Project(proj_root)
    if recorded.parent.is_relative_to(comparable_path(candidate.worktrees_dir)):
        return False
    if not current.projects:
        return True
    proj_comparable = comparable_path(proj_root)
    return any(
        comparable_path(root) == proj_comparable or same_file(root, proj_root)
        for root in current.projects
    )


def _project_lock_for_backlink(
    backlink: Path,
) -> contextlib.AbstractContextManager[None]:
    """Return ``project_lock`` for ``backlink``'s project, or a no-op context."""
    proj_root = root_from_worktree_admin(backlink, backlink.name)
    if proj_root is not None and is_managed_project_root(proj_root):
        return project_lock(Project(proj_root))
    return contextlib.nullcontext()


def _repair_linked_task_child(
    child: Path,
    dot_git: Path,
    backlink: Path,
) -> tuple[bool, str | None]:
    """Repair ``child`` when its ``backlink`` points to a missing-target admin dir."""
    with _project_lock_for_backlink(backlink):
        recorded = read_admin_gitdir(backlink)
        if (
            recorded is None
            or recorded == comparable_path(dot_git)
            or same_file(recorded, dot_git)
            or recorded.exists()
        ):
            return False, None
        changed, warning = _write_worktree_link(backlink, child)
        if changed:
            logger.info("repaired task worktree %s", child)
        return changed, warning


def _repair_relative_task_child(
    current: Task,
    child: Path,
    backlink: Path,
) -> tuple[bool, str | None]:
    """Repair a moved relative-link task checkout by matching ``current.projects``."""
    matched = _match_task_project_for_relative_move(current, child, backlink)
    if matched is None:
        return False, None
    admin_dir = matched.main / ".git" / WORKTREES_DIR / backlink.name
    with project_lock(matched):
        recorded = read_admin_gitdir(admin_dir)
        if recorded is None or (
            recorded.exists() and not same_file(recorded, child / ".git")
        ):
            return False, None
        changed, warning = _write_worktree_link(admin_dir, child)
        if changed:
            logger.info("repaired cross-depth task worktree %s", child)
        return changed, warning


def _repair_missing_target_backlink_child(
    current: Task,
    child: Path,
    backlink: Path,
    recorded: Path,
    *,
    is_relative: bool,
) -> tuple[bool, str | None]:
    """Repair ``child`` when ``backlink``'s recorded target is missing."""
    if not is_relative or _backlink_belongs_to_task(current, backlink, recorded):
        return _repair_linked_task_child(child, child / ".git", backlink)
    changed, warning = _repair_relative_task_child(current, child, backlink)
    if changed or warning is not None:
        return changed, warning
    missing_warning = (
        f"{child.name}: project moved or missing; "
        "run `git-wt repair` inside that project"
    )
    return False, missing_warning


def _repair_existing_backlink_child(
    current: Task,
    child: Path,
    dot_git: Path,
    backlink: Path,
    *,
    is_relative: bool,
) -> tuple[bool, str | None]:
    """Repair ``child`` when its ``backlink`` points to an existing admin dir."""
    recorded = read_admin_gitdir(backlink)
    if recorded is None or (
        recorded == comparable_path(dot_git) and backlink == canonical_root(backlink)
    ):
        return False, None
    if same_file(recorded, dot_git):
        with _project_lock_for_backlink(backlink):
            locked_recorded = read_admin_gitdir(backlink)
            if locked_recorded is None or not same_file(locked_recorded, dot_git):
                return False, None
            return _write_worktree_link(backlink, child)
    if not recorded.exists():
        return _repair_missing_target_backlink_child(
            current,
            child,
            backlink,
            recorded,
            is_relative=is_relative,
        )
    if is_relative:
        changed, warning = _repair_relative_task_child(current, child, backlink)
        if changed or warning is not None:
            return changed, warning
    return False, f"{child.name}: {LIVE_CHECKOUT_CONFLICT}"


def _repair_task_child(
    current: Task,
    child: Path,
) -> tuple[bool, str | None]:
    """Repair one worktree folder ``child`` inside ``current``; task lock is held."""
    try:
        if child.is_symlink():
            return False, None
    except OSError:
        return False, None
    canonical_child = canonical_root(child)
    dot_git = canonical_child / ".git"
    info = read_gitdir_pointer_info(dot_git)
    if info is None:
        return False, None
    backlink, is_relative = info
    if read_admin_gitdir(backlink) is not None:
        return _repair_existing_backlink_child(
            current,
            canonical_child,
            dot_git,
            backlink,
            is_relative=is_relative,
        )
    if is_relative:
        changed, warning = _repair_relative_task_child(
            current,
            canonical_child,
            backlink,
        )
        if changed or warning is not None:
            return changed, warning
    warning = (
        f"{child.name}: project moved or missing; "
        "run `git-wt repair` inside that project"
    )
    return False, warning


def repair_task_folder(current: Task) -> TaskRepairResult:
    """Repair worktree links of checkouts inside a moved task folder ``current``."""
    repaired: list[str] = []
    warnings: list[str] = []
    with task_lock(current.path):
        fresh = task.task_at(current.path)
        if fresh is None:
            raise GitWtError(task.NOT_A_TASK)
        for child in sorted(fresh.path.iterdir()):
            changed, warning = _repair_task_child(fresh, child)
            if changed:
                repaired.append(child.name)
            if warning is not None:
                warnings.append(warning)
    return TaskRepairResult(tuple(repaired), tuple(warnings))


def _resolve_destination(project: Project, target: str) -> Path:
    """Map ``git-wt rename <target>`` to its destination path.

    A bare name (no ``/`` and not starting with ``~``) names a sibling of
    ``project.root``; a path with ``/`` or ``~`` resolves from the working directory.
    """
    trimmed = target.rstrip("/") if target != "/" else target
    if not trimmed or trimmed in {".", ".."}:
        msg = f"invalid destination name: {target!r}"
        raise GitWtError(msg)
    if "/" not in trimmed and not trimmed.startswith("~"):
        raw = project.root.parent / trimmed
    else:
        expanded = Path(trimmed).expanduser()
        raw = expanded if expanded.is_absolute() else Path.cwd() / expanded
    if raw.name in {"", ".", ".."}:
        resolved = raw.resolve()
        if resolved.name in {"", ".", ".."}:
            msg = f"invalid destination path: {target!r}"
            raise GitWtError(msg)
        parent, name = resolved.parent, resolved.name
    else:
        parent, name = raw.parent.resolve(), raw.name
    if not parent.is_dir():
        msg = f"destination parent directory does not exist: {parent}"
        raise GitWtError(msg)
    return canonical_path_on_disk(parent) / name


def _is_inside_task_folder(folder: Path) -> bool:
    """Return whether ``folder`` or any of its ancestors holds a task config."""
    for candidate in (folder, *folder.parents):
        try:
            if (candidate / TASK_CONFIG).is_file():
                return True
        except OSError:
            continue
    return False


def _check_enclosing_destination(old_canonical: Path, dest: Path) -> None:
    """Raise ``GitWtError`` if ``dest`` sits inside a task folder or git-wt project."""
    if _is_inside_task_folder(dest.parent):
        msg = f"{dest} is inside a git-wt task folder; choose another path"
        raise GitWtError(msg)
    try:
        enclosing = find_project(nearest_existing_parent(dest.parent), allow_moved=True)
    except NotAProjectError:
        return
    if comparable_path(enclosing.root) == old_canonical:
        msg = f"cannot move {old_canonical} inside its own worktree ({dest})"
        raise GitWtError(msg)
    msg = (
        f"{dest} is inside another git-wt managed project at {enclosing.root}; "
        "choose another path"
    )
    raise GitWtError(msg)


def _validate_destination(old_root: Path, dest: Path) -> None:
    """Raise ``GitWtError`` unless ``old_root`` can be renamed to ``dest``."""
    old_canonical = canonical_root(old_root)
    if dest.is_symlink():
        msg = f"destination already exists: {dest}"
        raise GitWtError(msg)
    dest_comparable = comparable_path(dest)
    if dest_comparable != old_canonical:
        if dest_comparable.is_relative_to(old_canonical):
            msg = f"cannot move {old_canonical} inside itself ({dest})"
            raise GitWtError(msg)
        if old_canonical.is_relative_to(dest_comparable):
            msg = f"cannot move {old_canonical} onto its ancestor ({dest})"
            raise GitWtError(msg)
    if dest.exists(follow_symlinks=False):
        if not same_file(old_canonical, dest):
            msg = f"destination already exists: {dest}"
            raise GitWtError(msg)
        if old_canonical.name == dest.name:
            msg = f"project is already at {old_canonical}"
            raise GitWtError(msg)
        return
    _check_enclosing_destination(old_canonical, dest)


def _cwd_safely() -> Path | None:
    """Return the canonical current working directory, or ``None`` if unavailable."""
    try:
        return canonical_root(Path.cwd())
    except OSError:
        return None


def _relative_cwd(cwd: Path | None, base: Path) -> Path | None:
    """Return ``cwd`` relative to ``base`` when inside it, else ``None``."""
    if cwd is None:
        return None
    try:
        return cwd.relative_to(comparable_path(base))
    except ValueError:
        return None


def _follow_renamed_task_cwd(
    cwd: Path | None,
    renamed_tasks: Sequence[RenamedTaskWorktree],
) -> Path | None:
    """Move process cwd and return the target if ``cwd`` was in a renamed task dir."""
    if cwd is None:
        return None
    for renamed in renamed_tasks:
        rel = _relative_cwd(cwd, renamed.old_path)
        if rel is not None:
            destination = renamed.new_path / rel
            os.chdir(destination)
            return destination
    return None


def _move_directory(old_root: Path, dest: Path) -> None:
    """Atomically move ``old_root`` to ``dest``; raise ``GitWtError`` on failure."""
    try:
        old_root.rename(dest)
    except OSError as exc:
        if exc.errno == errno.EXDEV:
            old_q = console.shell_path(old_root)
            dest_q = console.shell_path(dest)
            msg = (
                f"cannot atomically move across filesystems ({old_root} -> {dest});"
                f" run: mv {old_q} {dest_q} && cd {dest_q} && git-wt repair"
            )
            raise GitWtError(msg) from exc
        msg = f"cannot move {old_root} to {dest}: {exc.strerror}"
        raise GitWtError(msg) from exc


def rename_project(project: Project, target: str) -> RenameResult:
    """Rename or move ``project`` to ``target`` and repair all links and configs."""
    old_root = canonical_root(project.root)
    dest = _resolve_destination(project, target)
    _validate_destination(old_root, dest)
    start_cwd = _cwd_safely()
    rel_in_project = _relative_cwd(start_cwd, old_root)

    new_project = Project(dest)
    with _lock_project_with_tasks(
        project,
        [new_project],
        lambda: _discover_tasks_for_lock(project, old_root),
    ):
        _validate_destination(old_root, dest)
        _move_directory(old_root, dest)
        new_root = canonical_root(dest)
        moved_cwd: Path | None = None
        if rel_in_project is not None:
            moved_cwd = new_root / rel_in_project
            os.chdir(moved_cwd)
        logger.info("renamed project %s -> %s", old_root, new_root)
        try:
            moved_project = Project(new_root)
            discovery = _discover(moved_project, old_root=old_root)
            result = _execute_project_repair(moved_project, discovery)
        except (GitWtError, OSError) as exc:
            if moved_cwd is not None:
                shell.follow(moved_cwd, "project")
            moved_note = (
                f"moved {console.tilde_path(old_root)} to "
                f"{console.tilde_path(new_root)}, but repair failed ({exc}); "
                "run: git-wt repair"
            )
            error_type = type(exc) if isinstance(exc, GitWtError) else GitWtError
            raise error_type(moved_note) from exc
        if moved_cwd is None:
            moved_cwd = _follow_renamed_task_cwd(
                start_cwd,
                result.task_worktrees_renamed,
            )
    return RenameResult(old_root, new_root, moved_cwd, result)
