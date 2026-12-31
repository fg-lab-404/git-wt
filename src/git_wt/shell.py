# Copyright (c) 2026 git-wt contributors
# SPDX-License-Identifier: LicenseRef-MITNC-1.1
# Rights-Reserved: TDM reserved under EU 2019/790 Art. 4(3), subject to LICENSE

"""Shell integration: the functions ``shell-init`` prints, and their cd requests."""

import os
from dataclasses import dataclass
from pathlib import Path

from git_wt import console
from git_wt.log import logger
from git_wt.tempdir import TEMP_DIR

CD_FILE_ENV = "GIT_WT_CD_FILE"
LOADED_ENV = "GIT_WT_SHELL_INIT"
COMPLETE_VAR = "_GIT_WT_COMPLETE"
SHELLS_DIR = Path(__file__).with_name("shells")
FUNCTIONS_FILE = SHELLS_DIR / "shell.sh"
COMPLETION_FILES = {
    "bash": SHELLS_DIR / "completion.bash",
    "zsh": SHELLS_DIR / "completion.zsh",
}
TEMP_DIR_MARK = "@GIT_WT_TEMP_DIR@"
RC_FILES = {"bash": ".bashrc", "zsh": ".zshrc"}


@dataclass
class _Run:
    """What this run knows about the shell function that started git-wt."""

    cd_file: str = ""
    missed_cd: bool = False  # a cd was asked for with no shell function to run it


_run = _Run()


def completing() -> str | None:
    """Return the shell this run completes for (``bash``, ``zsh``), or ``None``.

    Click reads ``COMPLETE_VAR`` as ``<shell>_<instruction>``; an empty value means
    a normal run.
    """
    return os.environ.get(COMPLETE_VAR, "").partition("_")[0] or None


def claim_cd_file() -> None:
    """Take ``GIT_WT_CD_FILE`` out of the environment; child processes never see it."""
    _run.cd_file = os.environ.pop(CD_FILE_ENV, "")
    _run.missed_cd = False


def cd_or_hint(path: Path) -> None:
    """Move the shell into ``path`` after git-wt exits, or print the ``cd`` to run.

    shell integration loaded  -> the shell moves into path
    not loaded                -> prints a blank line, then "  cd <path>"
    """
    if not request_cd(path):
        console.echo()
        console.echo(f"  cd {console.shell_path(path)}")


def request_cd(path: Path) -> bool:
    """Ask the shell function that ran git-wt to cd into ``path`` afterwards.

    Return whether the request was written; callers print a ``cd`` hint otherwise.
    The shell function creates the cd file in git-wt's temp directory; git-wt only
    ever overwrites it.
    """
    cd_file = _run.cd_file
    if not cd_file:
        _run.missed_cd = True
        return False
    try:
        TEMP_DIR.overwrite(Path(cd_file), os.fsencode(path.absolute()))
    except OSError as exc:
        logger.warning("could not write the cd request to %s: %s", cd_file, exc)
        return False
    logger.info("asked the shell to cd to %s", path)
    return True


def follow(moved_to: Path | None, what: str) -> None:
    """Move the shell to ``moved_to``, where git-wt went from the removed ``what``."""
    if moved_to is not None and not request_cd(moved_to):
        console.note(
            f"your shell is still inside the removed {what}; "
            f"run: cd {console.shell_path(moved_to)}",
        )


def suggest_integration() -> None:
    """Print the rc-file line that loads the shell integration for the login shell.

    Prints only after a cd that no shell function was there to run, when the shell
    has no integration loaded, and only for shells git-wt has an integration for.
    """
    if not _run.missed_cd or os.environ.get(LOADED_ENV, ""):
        return
    name = Path(os.environ.get("SHELL", "")).name
    rc_file = RC_FILES.get(name)
    if rc_file is None:
        return
    base = os.environ.get("ZDOTDIR") if name == "zsh" else None
    rc_path = Path(base or Path.home()) / rc_file
    console.note(
        "to let git-wt move your shell, add this line to "
        f"{console.tilde_path(rc_path)}:\n"
        f'  eval "$(git-wt shell-init {name})"',
    )
