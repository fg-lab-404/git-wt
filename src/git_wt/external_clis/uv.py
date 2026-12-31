# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Thin wrappers over the uv commands git-wt relies on."""

from pathlib import Path

from git_wt import proc
from git_wt.errors import GitWtError


def executable() -> str:
    """Return the path of the uv executable.

    Raises:
        GitWtError: If uv is not on PATH.

    """
    return proc.executable("uv", "uv not found on PATH")


def tool_upgrade_reinstall(name: str) -> None:
    """Rebuild uv tool ``name`` from its source with its original install options.

    An editable install stays editable; the version is recomputed from the source.

    Raises:
        GitWtError: If uv is missing or exits non-zero.

    """
    args = ["tool", "upgrade", name, "--reinstall-package", name]
    uv = executable()
    # uv reads pyproject.toml and uv.toml from its working directory.
    result = proc.run([uv, *args], cwd=Path.home())
    if result.returncode != 0:
        raise GitWtError(proc.failure(f"uv {' '.join(args)}", result))
