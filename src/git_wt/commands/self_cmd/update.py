# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""``git-wt self update``: pull git-wt's checkout and reinstall git-wt from it."""

import json
import sys
from importlib.metadata import distribution
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import click

from git_wt import console, proc
from git_wt.errors import GitWtError
from git_wt.external_clis import git, uv

PACKAGE = "git-wt"


def _direct_url() -> dict[str, Any]:
    """Return the installed package's parsed ``direct_url.json``; ``{}`` without one."""
    text = distribution(PACKAGE).read_text("direct_url.json")
    return json.loads(text) if text is not None and text != "" else {}


def _installed_checkout() -> Path:
    """Return the local checkout that this uv tool install was built from.

    Raises:
        GitWtError: If git-wt does not run from a ``uv tool install`` environment,
            or that install was not built from a local directory.

    """
    if not (Path(sys.prefix) / "uv-receipt.toml").is_file():
        msg = (
            "git-wt self update updates a git-wt installed with uv tool install; "
            f"this one runs from {console.tilde_path(Path(sys.prefix))}"
        )
        raise GitWtError(msg)
    data = _direct_url()
    if "dir_info" not in data:
        msg = "git-wt was not installed from a local checkout"
        raise GitWtError(msg)
    checkout = Path(unquote(urlsplit(data["url"]).path))
    if not checkout.is_dir():
        shown = console.tilde_path(checkout)
        msg = f"the checkout git-wt was installed from is gone: {shown}"
        raise GitWtError(msg)
    return checkout


def _installed_version() -> str:
    """Return what the installed ``git-wt --version`` prints after ``git-wt, ``.

    Example:
        -> "version 0.2.1.dev22+g17902ef64"

    Raises:
        GitWtError: If the installed git-wt exits non-zero.

    """
    argv = [str(Path(sys.prefix) / "bin" / PACKAGE), "--version"]
    result = proc.run(argv, cwd=Path.home())
    if result.returncode != 0:
        raise GitWtError(proc.failure("git-wt --version", result))
    return result.stdout.strip().removeprefix(f"{PACKAGE}, ")


# git-wt self update
#   Fast-forwards the checkout the uv tool install was built from, then rebuilds
#   the install from it with the options it already has.
@click.command("update")
def cli() -> None:
    """Pull git-wt's checkout and reinstall git-wt from it.

    The checkout is the directory this uv tool install was built from. The
    reinstall keeps the install's mode, so an editable install stays editable. It
    refreshes the version, installs new dependencies, and runs even when the pull
    brings nothing. Open a new shell afterward to load shell integration changes.
    """
    checkout = _installed_checkout()
    uv.executable()  # Fails before the pull when uv is missing.
    before = _installed_version()
    git.pull_ff_only(checkout)
    uv.tool_upgrade_reinstall(PACKAGE)
    after = _installed_version()
    if before == after:
        console.ok(f"git-wt is up to date ({after})")
    else:
        console.ok(f"Updated git-wt\n  was: {before}\n  now: {after}")
        console.note("Open a new shell to load shell integration changes")
