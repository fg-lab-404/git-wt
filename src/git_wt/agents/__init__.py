# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Code-agent integrations and the registry of the ones git-wt knows."""

from collections.abc import Mapping

from git_wt.agents.base import CodeAgent
from git_wt.agents.claude_code import ClaudeCode
from git_wt.project import Project

AGENTS: tuple[CodeAgent, ...] = (ClaudeCode(),)
BY_NAME: Mapping[str, CodeAgent] = {agent.cli_friendly_name: agent for agent in AGENTS}


def detected(project: Project) -> list[CodeAgent]:
    """Return the agents that are set up for ``project``."""
    return [agent for agent in AGENTS if agent.detect(project)]


__all__ = ["AGENTS", "BY_NAME", "CodeAgent", "detected"]
