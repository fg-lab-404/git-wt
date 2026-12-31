# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Result types shared across git-wt."""

from dataclasses import dataclass
from enum import StrEnum, auto


class IntegrationState(StrEnum):
    """Whether an integration is in place."""

    ENABLED = auto()
    DISABLED = auto()


@dataclass(frozen=True)
class ActionOutcome:
    """What an action did, worded for the user.

    Attributes:
        changed: Whether the action changed anything.
        message: What it did.
        notes: Follow-up hints.

    """

    changed: bool
    message: str
    notes: tuple[str, ...] = ()
