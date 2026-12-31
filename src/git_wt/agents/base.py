# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""The interface a code-agent integration implements."""

from enum import StrEnum, auto
from functools import cached_property
from pathlib import Path
from typing import Protocol

from git_wt import naming
from git_wt.project import Project
from git_wt.utils import ActionOutcome, IntegrationState


class WorkTreeSupportType(StrEnum):
    """How much of the worktree lifecycle an agent hands to git-wt.

    ``FULL``: git-wt creates and removes the agent's worktrees.
    ``CREATE_ONLY``: the agent creates each worktree, then runs
    ``git-wt hook worktree-setup`` inside it.
    """

    FULL = auto()
    CREATE_ONLY = auto()


class CodeAgent(Protocol):
    """A code agent whose worktrees git-wt creates or sets up."""

    display_name: str
    config_dir: Path
    worktree_support: WorkTreeSupportType

    @cached_property
    def cli_friendly_name(self) -> str:
        """Return ``display_name`` as a CLI argument, e.g. ``claude-code``."""
        return naming.sanitize_component(self.display_name)

    def detect(self, project: Project) -> bool:
        """Return whether main/ has the agent's configuration directory."""
        return (project.main / self.config_dir).is_dir()

    def state(self, project: Project) -> IntegrationState:
        """Return whether the agent is connected to git-wt."""
        ...

    def enable(self, project: Project, *, command: str) -> ActionOutcome:
        """Connect the agent to git-wt, which it invokes as ``command``."""
        ...

    def disable(self, project: Project) -> ActionOutcome:
        """Disconnect the agent from git-wt; its other settings stay."""
        ...
