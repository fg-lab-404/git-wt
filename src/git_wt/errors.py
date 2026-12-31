# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Exception types and the process exit codes they map to."""

from collections.abc import Sequence
from enum import IntEnum


class ExitCode(IntEnum):
    """Process exit statuses."""

    OK = 0
    FAILURE = 1
    USAGE = 2
    CONFIG = 3
    GIT = 4
    LOCK = 5


class GitWtError(Exception):
    """A user-facing failure. ``exit_code`` becomes the process exit status."""

    exit_code = ExitCode.FAILURE


class NotAProjectError(GitWtError):
    """The starting directory is not inside a git-wt project."""


class ConfigError(GitWtError):
    """A project config or task config is missing, malformed, or invalid."""

    exit_code = ExitCode.CONFIG


class UnsupportedRemoteError(GitWtError):
    """No remote of the repository points to a host the provider recognizes."""


class GitError(GitWtError):
    """A git subprocess failed."""

    exit_code = ExitCode.GIT


class LockTimeoutError(GitWtError):
    """A project or task folder lock was not acquired before the timeout."""

    exit_code = ExitCode.LOCK


class HookError(GitWtError):
    """A project hook command exited non-zero."""


def raise_failures(failed: Sequence[str], total: int, what: str) -> None:
    """Raise when any of ``total`` items failed, naming the ``failed`` ones.

    ["web"], 2, "repo"          -> error: 1 of 2 repo(s) failed: web
    ["u/dana/a"], 3, "removal"  -> error: 1 of 3 removal(s) failed: u/dana/a
    [], 2, "repo"               -> returns
    """
    if failed:
        msg = f"{len(failed)} of {total} {what}(s) failed: {', '.join(failed)}"
        raise GitWtError(msg)
