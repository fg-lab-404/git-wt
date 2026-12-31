# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Claude Code: worktree hooks in ``.claude/settings.local.json``."""

import json
import os
import shlex
import stat
import tempfile
from pathlib import Path
from typing import override

from git_wt import console
from git_wt.agents.base import CodeAgent, WorkTreeSupportType
from git_wt.errors import ConfigError, GitWtError
from git_wt.project import Project
from git_wt.utils import ActionOutcome, IntegrationState

SETTINGS_FILE = "settings.local.json"
NEW_SETTINGS_MODE = 0o600
HOOK_TIMEOUT = 600
EVENTS = (
    ("WorktreeCreate", "worktree-create"),
    ("WorktreeRemove", "worktree-remove"),
)
SUBCOMMANDS = frozenset(sub for _, sub in EVENTS)
# Claude Code's built-in worktree support reads .worktreeinclude, but once git-wt's
# hook is installed it no longer does. Users who relied on that file are warned to
# move its entries to the git-wt config.
WORKTREEINCLUDE = ".worktreeinclude"


def worktreeinclude_hint(project: Project) -> str:
    """Return the fix for a ``.worktreeinclude``, naming the config ``project`` uses."""
    shared = project.shared_config_path
    config = shared if shared.is_file() else project.local_config_path
    return f"move its entries to [manifest] copy in {console.tilde_path(config)}"


def has_worktreeinclude(main: Path) -> bool:
    """Return whether ``main`` has a Claude Code ``.worktreeinclude`` file."""
    return (main / WORKTREEINCLUDE).is_file()


def _is_ours(entry: object) -> bool:
    if not isinstance(entry, dict) or entry.get("type") != "command":
        return False
    command = entry.get("command")
    if not isinstance(command, str):
        return False
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    match argv:
        case [executable, "hook", sub]:
            return Path(executable).name == "git-wt" and sub in SUBCOMMANDS
        case _:
            return False


def _describe(entry: object) -> str:
    if isinstance(entry, dict):
        command = entry.get("command")
        if isinstance(command, str):
            return f"command: {command}"
        return f"type: {entry.get('type', '?')}"
    return repr(entry)


def _as_object(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    return {str(key): item for key, item in value.items()}


def _read(path: Path) -> dict[str, object]:
    if not path.exists():
        return {}
    try:
        data = _as_object(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        msg = f"{path}: cannot read settings: {exc}"
        raise ConfigError(msg) from exc
    if data is None:
        msg = f"{path}: expected a JSON object at the top level"
        raise ConfigError(msg)
    return data


def _write(path: Path, data: dict[str, object]) -> None:
    """Replace the file ``path`` resolves to, keeping its mode (new files: 0600)."""
    target = path.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(target.stat().st_mode) if target.exists() else NEW_SETTINGS_MODE
    fd, name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    tmp = Path(name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        tmp.replace(target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _hooks(data: dict[str, object], path: Path) -> dict[str, object]:
    hooks = _as_object(data.get("hooks", {}))
    if hooks is None:
        msg = f"{path}: 'hooks' must be a JSON object"
        raise ConfigError(msg)
    return hooks


def _groups(hooks: dict[str, object], event: str, path: Path) -> list[object]:
    groups = hooks.get(event, [])
    if not isinstance(groups, list):
        msg = f"{path}: 'hooks.{event}' must be a JSON array"
        raise ConfigError(msg)
    return list(groups)


def _event_entries(hooks: dict[str, object], event: str, path: Path) -> list[object]:
    """Return every hook entry registered for ``event``, across its groups."""
    return [entry for group in _groups(hooks, event, path) for entry in _entries(group)]


def _entries(group: object) -> list[object]:
    if isinstance(group, dict):
        entries = group.get("hooks")
        if isinstance(entries, list):
            return list(entries)
    return [group]


def _without_ours(group: object) -> object | None:
    """Return ``group`` without git-wt's entries, or ``None`` if none remain."""
    entries = _entries(group)
    remaining = [entry for entry in entries if not _is_ours(entry)]
    if not remaining:
        return None
    if remaining == entries or not isinstance(group, dict):
        return group
    return {**group, "hooks": remaining}


class ClaudeCode(CodeAgent):
    """The Claude Code integration."""

    display_name = "Claude Code"
    config_dir = Path(".claude")
    worktree_support = WorkTreeSupportType.FULL

    def _settings(self, project: Project) -> Path:
        return project.main / self.config_dir / SETTINGS_FILE

    @override
    def state(self, project: Project) -> IntegrationState:
        """Return whether Claude Code is connected to git-wt."""
        path = self._settings(project)
        hooks = _hooks(_read(path), path)
        if all(
            any(map(_is_ours, _event_entries(hooks, event, path)))
            for event, _ in EVENTS
        ):
            return IntegrationState.ENABLED
        return IntegrationState.DISABLED

    @override
    def enable(self, project: Project, *, command: str) -> ActionOutcome:
        """Write git-wt's hooks, replacing stale ones; refuse third-party hooks."""
        path = self._settings(project)
        data = _read(path)
        hooks = _hooks(data, path)
        changed = False
        for event, sub in EVENTS:
            entries = _event_entries(hooks, event, path)
            foreign = [entry for entry in entries if not _is_ours(entry)]
            if foreign:
                msg = (
                    f"Existing {event} hook found:\n  {_describe(foreign[0])}\n\n"
                    "Refusing to overwrite. Remove it manually, then re-run."
                )
                raise GitWtError(msg)
            hook = {
                "type": "command",
                "command": f"{shlex.quote(command)} hook {sub}",
                "timeout": HOOK_TIMEOUT,
            }
            if entries == [hook]:
                continue
            hooks[event] = [{"hooks": [hook]}]
            changed = True
        if changed:
            data["hooks"] = hooks
            _write(path, data)
        status = "installed" if changed else "already installed"
        notes: tuple[str, ...] = ()
        if has_worktreeinclude(project.main):
            ignored = f"{WORKTREEINCLUDE} is not processed once the hook is installed"
            notes = (f"{ignored}; {worktreeinclude_hint(project)}",)
        return ActionOutcome(
            changed=changed,
            message=f"hooks {status} in {path.relative_to(project.root)}",
            notes=notes,
        )

    @override
    def disable(self, project: Project) -> ActionOutcome:
        """Strip git-wt's hooks; drop emptied arrays and an emptied ``hooks`` object."""
        path = self._settings(project)
        data = _read(path)
        hooks = _hooks(data, path)
        changed = False
        for event, _ in EVENTS:
            groups = _groups(hooks, event, path)
            kept = [group for group in map(_without_ours, groups) if group is not None]
            if kept == groups:
                continue
            changed = True
            if kept:
                hooks[event] = kept
            else:
                del hooks[event]
        if not changed:
            return ActionOutcome(changed=False, message="nothing to remove")
        if hooks:
            data["hooks"] = hooks
        else:
            del data["hooks"]
        _write(path, data)
        return ActionOutcome(changed=True, message="hooks removed")
