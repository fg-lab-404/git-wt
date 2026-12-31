# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Steps that bring a project made by an older git-wt up to the current layout."""

import contextlib
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from git_wt import console
from git_wt.errors import ConfigError
from git_wt.project import Project


@dataclass(frozen=True)
class MigrationStep:
    """One layout change ``git-wt self migrate`` checks for and applies.

    Attributes:
        check: Returns the warning with its fix, or ``None`` when no change is due.
        apply: Makes the change and returns a message saying what it did.

    """

    check: Callable[[Project], str | None]
    apply: Callable[[Project], str]


def _untracked_config_problem(project: Project) -> str | None:
    """Describe an uncommitted ``main/tooling/git-wt.toml``, or return ``None``."""
    if not project.shared_config_path.is_file() or project.shared_config_committed():
        return None
    shown = console.tilde_path(project.shared_config_path)
    return (
        f"{shown} is not committed, and git clean deletes it "
        "(commit it, or run: git-wt self migrate)"
    )


def _move_untracked_config(project: Project) -> str:
    """Move the uncommitted config to the project root and return what was done."""
    shared = project.shared_config_path
    local = project.local_config_path
    shown_shared = console.tilde_path(shared)
    shown_local = console.tilde_path(local)
    stored_in = shared.parent.resolve()
    if not stored_in.is_relative_to(project.main.resolve()):
        msg = (
            f"{shown_shared} is stored outside main/, "
            f"in {console.tilde_path(stored_in)}; "
            f"copy the settings you need into {shown_local}, then remove the "
            "symlink in main/ that points there"
        )
        raise ConfigError(msg)
    if not project.local_config_present():
        shutil.copyfile(shared, local)
        shared.unlink()
        message = f"Moved {shown_shared} to {shown_local}"
    elif local.read_bytes() == shared.read_bytes():
        shared.unlink()
        message = f"Removed {shown_shared}; {shown_local} has the same settings"
    else:
        msg = (
            f"{shown_shared} and {shown_local} differ; merge them into "
            f"{shown_local}, then run: rm {console.shell_path(shared)}"
        )
        raise ConfigError(msg)
    with contextlib.suppress(OSError):
        if Path.cwd().resolve() != shared.parent.resolve():
            shared.parent.rmdir()
    return message


STEPS = (MigrationStep(_untracked_config_problem, _move_untracked_config),)


def pending(project: Project) -> list[tuple[MigrationStep, str]]:
    """Return each step ``project`` still needs, with the problem it fixes."""
    return [
        (step, problem)
        for step in STEPS
        if (problem := step.check(project)) is not None
    ]
